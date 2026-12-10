# handler.py
import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from exception.exception import OperatedException, ErrorCode

def set_error_handlers(app: FastAPI):

    # 클라이언트의 요청 처리에 따라 발생한 예외는 OperatedException로 처리
    @app.exception_handler(OperatedException)
    async def operated_exception_handler(request: Request, exc: OperatedException):
        return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": exc.code.value,
            "reason": exc.code.name,
            "message": exc.detail
        }
    )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # 요청 본문과 오류별 입력값(input)은 돌려주지 않는다. 회원가입·비밀번호 변경이 실패하면
        # 비밀번호가 응답에 그대로 실려 나갔다. 어느 필드가 왜 틀렸는지(loc, msg, type)만 준다.
        errors = [{k: e[k] for k in ("loc", "msg", "type") if k in e} for e in exc.errors()]
        return JSONResponse(
            status_code=422,
            content={
                "code": ErrorCode.INVALID_INPUT.value,
                "reason": ErrorCode.INVALID_INPUT.name,
                "message": "요청 값이 올바르지 않습니다.",
                "detail": errors,
            },
        )
    # 그 외 요청을 처리하다가 서버에서 예상치 못한 예외가 발생한 경우
    @app.exception_handler(Exception)
    async def server_side_exception_handler(request: Request, exc: Exception):
        # 내부 예외 내용(SQL, 경로, 접속 정보 등)은 응답에 싣지 않고 서버 로그로만 남긴다
        logging.getLogger("geomemo.error").error(
            "unhandled exception on %s %s", request.method, request.url.path, exc_info=exc
        )
        return JSONResponse(
            status_code=500,
            content={
                "code": ErrorCode.UNEXPECTED_ERROR.value,
                "reason": "UNEXPECTED_ERROR",
                "message": "요청을 처리하는 중 오류가 발생했습니다."
            }
        )
