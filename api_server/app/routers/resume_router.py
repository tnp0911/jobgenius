import json
import logging
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import apitally
from app.ai_agents.free_tier_multiagents import GraphState as FreeTierGraphState
from app.ai_agents.free_tier_multiagents import build_free_tier_graph
from app.auth.dependencies import get_current_user_id
from app.db.arq import get_arq_pool
from app.db.redis import get_redis_client
from app.helpers.arq_helper import (
    list_pending_analyses,
    refund_usage,
    remove_key_from_redis,
    remove_pending_analysis,
)
from app.helpers.auth_helper import is_premium_user
from app.helpers.limit_helper import increment_monthly_usage
from app.helpers.resume_helper import format_analyzer_result
from app.schemas.user import UserResponse
from app.services.resume_analyzer import convert_file_to_bytes, extract_text_from_resume
from app.services.resume_service import (
    delete_resume_by_id_and_version,
    get_resume_by_id_and_version_from_mongodb,
    get_resume_by_id_from_mongodb,
    get_resumes_from_mongodb,
)
from app.services.user_service import get_current_user
from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["resumes"])

ANALYZER_LIMIT = 3
JOB_FINDER_LIMIT = 1
FREE_ANALYZER_RESET_WINDOW = 60 * 60 * 24 * 7  # 7 days
PREMIUM_ANALYZER_RESET_WINDOW = 60 * 60 * 24 * 1  # 1 day
JOB_FINDER_RESET_WINDOW = 60 * 60 * 24 * 3  # 3 days


async def _load_owned_completed_result(job_id: str, user_id: int) -> str:
    """
    This function checks if the analysis job is completed and owned by the user, and returns the result if so.
    """
    redis_client = get_redis_client()
    progress_key = f"resume_analysis:{job_id}:progress"
    progress = await redis_client.hgetall(progress_key)  # type: ignore

    if not progress:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analysis job not found.",
        )

    if str(progress.get("current_user_id")) != str(user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this analysis.",
        )

    job_status = progress.get("status")
    if job_status != "COMPLETED":
        if job_status == "FAILED":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Analysis job failed.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Analysis job is not completed yet.",
        )

    result_json = await redis_client.get(f"resume_analysis:{job_id}:result")
    if not result_json:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analysis result not found or has expired.",
        )
    return result_json


@router.post("/api/resume/analyze")
async def analyze_resume_free_tier_route(
    request: Request,
    resume_pdf: Annotated[UploadFile, File(...)],  # required
    jd_text: Annotated[str, Form()] = "",  # optional
    user_goal: Annotated[str, Form()] = "",  # optional
    anonymous_uuid: Annotated[str | None, Cookie()] = None,
):
    free_usage_reserved = False
    anonymous_usage_reserved = False
    free_usage_key = ""
    anonymous_usage_key = ""
    try:
        if request.cookies.get("access_token"):
            current_user_id = get_current_user_id(request)
            apitally.set_consumer(current_user_id)
            if current_user_id:
                redis_client = get_redis_client()
                free_usage_key = f"free_resume_analyzer_usage:{current_user_id}"
                usage = await redis_client.incr(free_usage_key)
                if usage == 1:
                    await redis_client.expire(
                        free_usage_key, FREE_ANALYZER_RESET_WINDOW
                    )
                if usage and int(usage) > ANALYZER_LIMIT:
                    await refund_usage(free_usage_key)
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="You have reached the maximum number of resume analyses for free tier.",
                    )
                free_usage_reserved = True
        if anonymous_uuid:
            anonymous_usage_key = f"usage:{anonymous_uuid}"
            await increment_monthly_usage(anonymous_uuid)
            anonymous_usage_reserved = True
        resume_bytes = await convert_file_to_bytes(resume_pdf)
        if not resume_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File is empty.",
            )
        resume_filename = resume_pdf.filename
        if not resume_filename:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Filename is missing. Please provide a proper filename.",
            )
        resume_text = extract_text_from_resume(resume_filename, resume_bytes)
        free_tier_analyzer = await build_free_tier_graph()
        state: FreeTierGraphState = {
            "resume_text": resume_text,
            "jd_text": jd_text,
            "user_goal": user_goal,
            "intent": {},
            "analyzer": {},
            "ats": {},
            "feedback": {},
        }
        result = await free_tier_analyzer.ainvoke(state)
        returned_result = format_analyzer_result(result)
        return JSONResponse(content=returned_result, status_code=status.HTTP_200_OK)
    except HTTPException:
        if free_usage_reserved:
            await refund_usage(free_usage_key)
        if anonymous_usage_reserved:
            await refund_usage(anonymous_usage_key)
        raise
    except ValueError as e:
        if free_usage_reserved:
            await refund_usage(free_usage_key)
        if anonymous_usage_reserved:
            await refund_usage(anonymous_usage_key)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error analyzing resume: {e}")
        if free_usage_reserved:
            await refund_usage(free_usage_key)
        if anonymous_usage_reserved:
            await refund_usage(anonymous_usage_key)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while analyzing the resume. Please try again later.",
        )


@router.post("/api/resume/analyze/premium")
async def analyze_resume_premium_route(
    resume_pdf: Annotated[UploadFile, File(...)],  # required
    jd_text: Annotated[str, Form()] = "",  # optional
    user_goal: Annotated[str, Form()] = "",  # optional
    includes_job_finder: Annotated[bool, Form()] = False,  # optional
    is_premium_user: Annotated[bool, Depends(is_premium_user)] = False,
    current_user: Annotated[UserResponse | None, Depends(get_current_user)] = None,
):
    """
    Analyze the resume for premium users
    Description:
    - Work the same as the free tier analyzer, but with more advanced features
    - Store the resume to MongoDB in the background
    System parameters:
    - current_user_id: The ID of the current user, to track the usage
    - is_premium_user: Whether the current user is a premium user
    Must have parameters from client:
    - resume_pdf: The resume PDF file
    - jd_text: The job description text
    - user_goal: The user's goal
    - includes_job_finder: Whether to include the job finder
    Returns:
    - The analysis result in JSON format
    """
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: User must be logged in to access this endpoint.",
        )
    if not is_premium_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action is only available to PREMIUM users.",
        )
    apitally.set_consumer(current_user.uid)
    analyzer_reserved = False
    job_finder_reserved = False
    usage_key = ""
    job_finder_usage_key = ""
    try:
        current_user_id = current_user.uid if current_user else None
        redis_client = get_redis_client()
        usage_key = f"premium_resume_analyzer_usage:{current_user_id}"
        usage = await redis_client.incr(usage_key)
        if usage == 1:
            await redis_client.expire(usage_key, PREMIUM_ANALYZER_RESET_WINDOW)
        if usage and int(usage) > ANALYZER_LIMIT:
            await refund_usage(usage_key)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You have reached the maximum number of resume analyses for today.",
            )
        analyzer_reserved = True

        arq_pool = get_arq_pool()
        job_id = str(uuid4())
        message = ""
        if includes_job_finder:
            job_finder_usage_key = (
                f"job_search_with_prompt_premium_limit:{current_user_id}"
            )
            job_finder_usage = await redis_client.incr(job_finder_usage_key)
            if job_finder_usage == 1:
                await redis_client.expire(job_finder_usage_key, JOB_FINDER_RESET_WINDOW)
            if job_finder_usage and int(job_finder_usage) > JOB_FINDER_LIMIT:
                await refund_usage(job_finder_usage_key)
                job_finder_usage_key = ""
                includes_job_finder = False
                message = "You have reached the maximum number of job finder calls."
            else:
                job_finder_reserved = True

        resume_bytes = await convert_file_to_bytes(resume_pdf)
        if not resume_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File is empty.",
            )
        resume_filename = resume_pdf.filename
        if not resume_filename:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Filename is missing. Please provide a proper filename.",
            )
        await redis_client.hset(
            f"resume_analysis:{job_id}:progress",
            mapping={
                "current_user_id": current_user_id,  # This is to verify after the job is done that the user is still the same
                "status": "QUEUED",
                "progress": 0,
            },
        )  # type: ignore
        await arq_pool.enqueue_job(
            "analyze_resume_premium_arq",
            job_id,
            current_user_id,
            resume_filename,
            resume_bytes,
            jd_text,
            user_goal,
            includes_job_finder,
            usage_key,
            job_finder_usage_key,
        )

        content = {
            "job_id": job_id,
            "message": message,
            "status": "QUEUED",
            "progress": 0,
        }
        return JSONResponse(content=content, status_code=status.HTTP_200_OK)
    except HTTPException:
        if analyzer_reserved:
            await refund_usage(usage_key)
        if job_finder_reserved:
            await refund_usage(job_finder_usage_key)
        raise
    except ValueError as e:
        if analyzer_reserved:
            await refund_usage(usage_key)
        if job_finder_reserved:
            await refund_usage(job_finder_usage_key)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        if analyzer_reserved:
            await refund_usage(usage_key)
        if job_finder_reserved:
            await refund_usage(job_finder_usage_key)
        logger.error(f"Error analyzing resume: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while analyzing the resume. Please try again later.",
        )


@router.get("/api/resume/analyze/progress/{job_id}")
async def get_resume_analysis_progress(
    job_id: str,
    current_user: Annotated[
        UserResponse | None,
        Depends(get_current_user),
    ],
    is_premium: Annotated[bool, Depends(is_premium_user)] = False,
):
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: User must be logged in to access.",
        )
    if not is_premium:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action is only available to PREMIUM users.",
        )
    apitally.set_consumer(current_user.uid)

    # Initialize redis for pubsub where socket_time is None for SSE connection
    import redis.asyncio as redis
    from app.core.config import settings

    redis_client_pubsub = redis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        decode_responses=True,
        encoding="utf-8",
        socket_connect_timeout=3,
        socket_timeout=None,
        socket_keepalive=True,
    )

    progress_key = f"resume_analysis:{job_id}:progress"

    # Subscribe FIRST to avoid missing events between hgetall and subscribe
    pubsub = redis_client_pubsub.pubsub()
    await pubsub.subscribe(progress_key)

    progress = await redis_client_pubsub.hgetall(progress_key)  # type: ignore

    if not progress:
        await pubsub.unsubscribe(progress_key)
        await pubsub.close()
        await pubsub.aclose()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analysis job not found.",
        )

    if str(progress.get("current_user_id")) != str(current_user.uid):
        await pubsub.unsubscribe(progress_key)
        await pubsub.close()
        await pubsub.aclose()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this analysis.",
        )

    async def event_generator():
        try:
            # Send current state first
            current_status = progress["status"]
            current_progress = int(progress["progress"])

            yield f"event: progress\ndata: {json.dumps({'job_id': job_id, 'status': current_status, 'progress': current_progress})}\n\n"

            # If already terminal, no need to listen further
            if current_status in {"COMPLETED", "FAILED"}:
                return

            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue

                yield f"event: progress\ndata: {message['data']}\n\n"

                # Stop once completed
                data = json.loads(message["data"])

                if data.get("status") in {"COMPLETED", "FAILED"}:
                    break

        finally:
            await pubsub.unsubscribe(progress_key)
            await pubsub.close()
            await pubsub.aclose()

    return EventSourceResponse(event_generator())  # type: ignore[arg-type]


@router.get("/api/resume/analyze/result/{job_id}")
async def get_resume_analysis_result(
    job_id: str, current_user: Annotated[UserResponse | None, Depends(get_current_user)]
):
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: User must be logged in to access.",
        )
    apitally.set_consumer(current_user.uid)
    result_json = await _load_owned_completed_result(job_id, current_user.uid)
    return JSONResponse(content=json.loads(result_json), status_code=status.HTTP_200_OK)


@router.get("/api/resume/analyze/pending")
async def get_pending_resume_analyses(
    current_user: Annotated[UserResponse | None, Depends(get_current_user)],
    is_premium: Annotated[bool, Depends(is_premium_user)] = False,
):
    """
    List completed analysis jobs the user still needs to accept/reject.
    Pending pointers live for 24 hours alongside the Redis result payload.
    """
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: User must be logged in to access.",
        )
    if not is_premium:
        return JSONResponse(content={"pending": []}, status_code=status.HTTP_200_OK)
    apitally.set_consumer(current_user.uid)
    try:
        pending = await list_pending_analyses(current_user.uid)
        return JSONResponse(
            content={"pending": pending},
            status_code=status.HTTP_200_OK,
        )
    except Exception as e:
        logger.error(f"Error getting pending resume analyses: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while getting pending analyses. Please try again later.",
        )


@router.get("/api/resumes")
async def get_resumes(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
):
    apitally.set_consumer(current_user_id)
    try:
        resumes = await get_resumes_from_mongodb(current_user_id)
        return JSONResponse(content=resumes, status_code=status.HTTP_200_OK)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting resumes: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while getting the resumes. Please try again later.",
        )


@router.get("/api/resumes/{resume_id}")
async def get_resume(
    resume_id: str,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    version: Annotated[int | None, Query()] = None,
):
    apitally.set_consumer(current_user_id)
    try:
        if version is None:
            resume = await get_resume_by_id_from_mongodb(current_user_id, resume_id)
            return JSONResponse(content=resume, status_code=status.HTTP_200_OK)
        else:
            resume = await get_resume_by_id_and_version_from_mongodb(
                current_user_id, resume_id, version
            )
            return JSONResponse(content=resume, status_code=status.HTTP_200_OK)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(f"Error getting resume: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while getting the resume. Please try again later.",
        )


@router.delete("/api/resumes/{resume_id}")
async def delete_resume(
    resume_id: str,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    version: Annotated[int, Query()],
):
    apitally.set_consumer(current_user_id)
    try:
        await delete_resume_by_id_and_version(current_user_id, resume_id, version)
        return JSONResponse(
            content={"message": "Resume deleted successfully."},
            status_code=status.HTTP_200_OK,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error deleting resume: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while deleting the resume. Please try again later.",
        )


@router.post("/api/resume/rerender/{job_id}")
async def rerender_resume(
    job_id: str,
    resume_full_filename: Annotated[str, Body(min_length=1)],
    version: Annotated[int, Body(ge=1)],
    is_premium: Annotated[bool, Depends(is_premium_user)] = False,
    current_user: Annotated[UserResponse | None, Depends(get_current_user)] = None,
):
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: User must be logged in to access.",
        )
    if not is_premium:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action is only available to PREMIUM users.",
        )
    filename = resume_full_filename.strip()
    if not filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="resume_full_filename is required.",
        )
    apitally.set_consumer(current_user.uid)
    try:
        await _load_owned_completed_result(job_id, current_user.uid)
        resume_id = f"{current_user.uid}_{Path(filename).stem}"
        await get_resume_by_id_and_version_from_mongodb(
            current_user.uid, resume_id, version
        )
        arq_pool = get_arq_pool()
        await arq_pool.enqueue_job(
            "rerender_resume_premium_arq",
            job_id,
            current_user.uid,
            filename,
            version,
        )
        # Hide from pending list immediately; worker also clears after overwrite.
        await remove_pending_analysis(current_user.uid, job_id)
        return JSONResponse(
            content={
                "job_id": job_id,
                "message": "Resume keep/rerender job queued.",
                "status": "QUEUED",
            },
            status_code=status.HTTP_200_OK,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rerendering resume: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while rerendering the resume. Please try again later.",
        )


@router.delete("/api/resume/analyze/result/{job_id}")
async def delete_resume_analysis_result(
    job_id: str,
    is_premium: Annotated[bool, Depends(is_premium_user)] = False,
    current_user: Annotated[UserResponse | None, Depends(get_current_user)] = None,
):
    """
    Delete the resume analysis result based on the job ID if user rejects the optimized resume
    """
    apitally.set_consumer(current_user.uid)
    try:
        if not current_user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized: User must be logged in to access.",
            )
        if not is_premium:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This action is only available to PREMIUM users.",
            )
        await _load_owned_completed_result(job_id, current_user.uid)
        await remove_key_from_redis(f"resume_analysis:{job_id}:progress")
        await remove_key_from_redis(f"resume_analysis:{job_id}:result")
        await remove_pending_analysis(current_user.uid, job_id)
        logger.info(f"Resume analysis result deleted successfully for job ID: {job_id}")
        return JSONResponse(
            content={
                "message": "Resume analysis result deleted successfully.",
            },
            status_code=status.HTTP_200_OK,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting resume analysis result: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SERVER_ERROR: An error occurred while deleting the resume analysis result. Please try again later.",
        )
