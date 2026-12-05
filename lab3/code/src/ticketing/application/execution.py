"""The desktop backend acknowledges task receipt separately from domain completion."""


def execute_task(operation, accepted):
    """Receipt means queued for checks, never authorized, allocated, paid or finally successful."""
    accepted()
    return operation()
