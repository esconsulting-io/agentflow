"""Nonterminal control flow for a pre-execution durable approval gate."""


class ApprovalDispatchParked(BaseException):
    """Unwind before side effects; park only after the producer has drained."""

    def __init__(self, job_id: str):
        super().__init__(job_id)
        self.job_id = job_id
