"""Resource limits shared by executable Skill archive producers and consumers."""

MAX_EXECUTABLE_ARCHIVE_BYTES = 512 * 1024
MAX_EXECUTABLE_UNPACKED_BYTES = 8 * 1024 * 1024
MAX_EXECUTABLE_MEMBERS = 256


def validate_executable_skill_limits(
    *,
    archive_bytes: int,
    unpacked_bytes: int,
    member_count: int,
) -> None:
    """Validate resource limits for an executable Skill archive."""
    limits = (
        ("raw archive size", archive_bytes, MAX_EXECUTABLE_ARCHIVE_BYTES),
        ("unpacked archive size", unpacked_bytes, MAX_EXECUTABLE_UNPACKED_BYTES),
        ("archive member count", member_count, MAX_EXECUTABLE_MEMBERS),
    )
    for label, value, maximum in limits:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"Skill {label} must be a non-negative integer")
        if value > maximum:
            raise ValueError(f"Skill {label} exceeds the executable limit of {maximum}")
