"""Hardened file-backed KillSwitchStorePort enforcing 0o700 dir, 0o600 file, O_NOFOLLOW, and fsync."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from trading_firm.domain.types import KillSwitchState


class FileKillSwitchStore:
    """Atomic 0o600 JSON file store. Any symlink, loosened mode, corruption, or read error raises."""

    def __init__(self, state_path: Path, *, enforce_strict_mode: bool = True) -> None:
        self.state_path = Path(state_path)
        self.enforce_strict_mode = enforce_strict_mode
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if enforce_strict_mode:
            parent_mode = stat.S_IMODE(parent.stat().st_mode)
            if parent_mode & 0o077:
                os.chmod(parent, 0o700)

    def _fsync_dir(self) -> None:
        dir_fd = os.open(str(self.state_path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def write(self, state: KillSwitchState) -> None:
        if self.state_path.is_symlink():
            raise PermissionError("Refusing to write kill switch through a symlink")

        payload = json.dumps(
            {
                "armed": state.armed,
                "reason": state.reason,
                "triggered_by": state.triggered_by,
                "triggered_at": state.triggered_at.isoformat() if state.triggered_at else None,
                "source": state.source,
                "cancelled_pending_orders": state.cancelled_pending_orders,
                "error_timestamps_utc": [ts.astimezone(UTC).isoformat() for ts in state.error_timestamps_utc],
                "reset_at": state.reset_at.isoformat() if state.reset_at else None,
                "reset_by": state.reset_by,
            },
            indent=2,
            sort_keys=True,
        ).encode("utf-8")

        tmp_path = self.state_path.with_suffix(".tmp")
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(tmp_path), flags, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)

        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, self.state_path)
        os.chmod(self.state_path, 0o600)
        self._fsync_dir()

    def read(self) -> KillSwitchState:
        if self.state_path.is_symlink():
            raise PermissionError("Kill switch state file is a symlink")
        if not self.state_path.exists():
            raise FileNotFoundError(f"Kill switch state file missing: {self.state_path}")

        st = os.lstat(self.state_path)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("Kill switch state path is not a regular file")
        mode = stat.S_IMODE(st.st_mode)
        if self.enforce_strict_mode and (mode & 0o077):
            raise PermissionError(
                f"Insecure kill switch file mode {oct(mode)}; must be 0o600 (no group/other access)"
            )

        raw = self.state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("armed"), bool):
            raise ValueError("Invalid kill switch JSON schema")

        raw_err_ts = data.get("error_timestamps_utc", [])
        if not isinstance(raw_err_ts, list):
            raise ValueError("error_timestamps_utc must be a list of ISO-8601 strings")
        # Legacy 'error_timestamps_mono' floats are intentionally discarded because monotonic
        # readings are meaningless across process restarts.
        err_ts = tuple(datetime.fromisoformat(str(x)).astimezone(UTC) for x in raw_err_ts)

        return KillSwitchState(
            armed=data["armed"],
            reason=str(data.get("reason", "")),
            triggered_by=str(data.get("triggered_by", "")),
            triggered_at=datetime.fromisoformat(data["triggered_at"]) if data.get("triggered_at") else None,
            source=str(data.get("source", "normal")),
            cancelled_pending_orders=int(data.get("cancelled_pending_orders", 0)),
            error_timestamps_utc=err_ts,
            reset_at=datetime.fromisoformat(data["reset_at"]) if data.get("reset_at") else None,
            reset_by=data.get("reset_by"),
        )
