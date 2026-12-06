"""Expected optional generation failures; all other failures propagate."""
import json

import httpx
from langchain_core.exceptions import OutputParserException
from openai import APIError
from pydantic import ValidationError
from requests import RequestException

from .rag_budget import RagBudgetExceeded


class InvalidGenerationOutput(ValueError):
    pass


# 可选调用超出预算时可以保留原草稿。EvaluationStopped、
# 权限异常、来源变动、数据库故障和程序错误仍向上抛出。
RECOVERABLE_GENERATION_ERRORS = (
    APIError, httpx.TransportError, RequestException, TimeoutError, ValidationError,
    OutputParserException, json.JSONDecodeError, InvalidGenerationOutput, RagBudgetExceeded,
)
