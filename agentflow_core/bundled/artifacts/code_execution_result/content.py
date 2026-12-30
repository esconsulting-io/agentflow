"""Persisted content of an execute_code run: the code, its output and its result or error."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

CodeLanguage = Literal["python", "javascript"]


class CodeDatasetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cache_id: StrictStr = Field(pattern=r"^cr_[a-f0-9]{12}$", description="Cached dataset loaded for the run.")
    rows: StrictInt = Field(ge=0, description="Rows loaded.")
    truncated: StrictBool = Field(description="Whether the cached dataset itself was truncated when it was cached.")


class CodeExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: CodeLanguage
    status: Literal["success", "error"] = Field(description="Whether the code ran to completion.")
    code: StrictStr = Field(min_length=1, description="Source that ran.")
    result: Any = Field(description="JSON form of `result` on success; null on error.")
    error: StrictStr | None = Field(description="Diagnostic on error; null on success.")
    stdout: StrictStr = Field(description="Captured console or print output.")
    stdout_truncated: StrictBool = Field(description="Whether stdout stopped at stdout_char_limit.")
    stdout_char_limit: StrictInt = Field(gt=0, description="Most stdout characters a run keeps.")
    execution_time: float = Field(ge=0, description="Seconds the sandbox run took.")
    dataset: CodeDatasetInput | None = Field(description="Cached dataset loaded for the run, when one was passed.")

    @model_validator(mode="after")
    def _outcome_matches_status(self) -> "CodeExecutionResult":
        if self.status == "success" and self.error is not None:
            raise ValueError("a successful run has no error")
        if self.status == "error" and (not self.error or self.result is not None):
            raise ValueError("a failed run has an error and no result")
        return self
