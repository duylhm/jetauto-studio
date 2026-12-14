"""Local evaluation jobs and confined artifact streaming."""
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from app.models.schemas import EvalCompareRequest, EvalExtractRequest, EvalJobRecord, EvalJobDetail, ErrorResponse
from app.security import PROTECTED_RESPONSES

router = APIRouter(prefix='/api/eval', tags=['eval'], responses=PROTECTED_RESPONSES)


@router.post('/compare', operation_id='startEvalCompare', response_model=EvalJobRecord)
async def compare(body: EvalCompareRequest, request: Request):
    return await request.app.state.eval_runner.start_compare(body.ref_bag_path, body.vint_bag_path,
        body.goal_thresh, body.speed, body.generate_gif)


@router.post('/extract', operation_id='startEvalExtract', response_model=EvalJobRecord)
async def extract(body: EvalExtractRequest, request: Request):
    return await request.app.state.eval_runner.start_extract(body.input_dir, body.rate_hz,
        body.max_pause_sec, body.force)


@router.get('/jobs/{job_id}', operation_id='getEvalJob', response_model=EvalJobDetail,
            responses={404: {'model': ErrorResponse}})
async def get_job(job_id: str, request: Request):
    return await request.app.state.eval_runner.get_detail(job_id)


@router.get('/jobs/{job_id}/artifacts/{filename}', operation_id='getEvalArtifact',
            response_class=FileResponse, responses={404: {'model': ErrorResponse},
                200: {'description': 'Generated evaluation artifact', 'content': {
                    'image/png': {'schema': {'type': 'string', 'format': 'binary'}},
                    'image/gif': {'schema': {'type': 'string', 'format': 'binary'}},
                    'application/json': {'schema': {'type': 'object'}}}}})
async def artifact(job_id: str, filename: str, request: Request):
    path, media_type = await request.app.state.eval_runner.artifact(job_id, filename)
    return FileResponse(path, media_type=media_type, filename=filename)
