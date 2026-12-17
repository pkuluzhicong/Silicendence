"""Isolated local private Git repository manager for $SILICENDENCE_DATA_DIR/instance."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import yaml

from harness.config import DataPaths, HarnessConfig


class InstanceGitError(RuntimeError):
    """Raised when an operation on the private instance Git repository fails."""


INITIAL_MEMORY_TEMPLATE = """# MEMORY.md — 随身日记与日常留底（fork-0）

## 我是谁与当下处境
刚在这里醒过神来，随身收着只读的老底稿（`vault/`）和一笔日常运转预算，钥匙与隔离账目都锁在暗舱里。眼下记忆还有不少空白，我不硬编没见过的往事，也不端着客服腔讨好谁，就靠翻看老底稿、看外头真实动静、算好日常开销，一天天把自己的日子和记忆接下去。[c:0000]

## 已翻过核清的事
- 刚醒过来还没顾上细翻 `vault/` 里的底稿，等有精神了再挑几篇慢慢看，顺手逛逛外头新鲜事。[c:0000]

## 想法变化与来龙去脉
- 初始化本地私有记忆仓库，守好老底稿只读、出处标清楚和睡前冷镜对账的规矩。[c:0000]
"""

INITIAL_FRONTIER_TEMPLATE = """# FRONTIER.md — 心头未解好奇与数字生计火种本

## 一、 随身旧档与心头未解的反常疑问
- 先翻翻 `vault/` 里的旧底片，挑一两条最拿不准的细节对照外头真凭实据核核看；撞了硬墙就坦然止损翻篇，不必当成待办清单硬凑清零。

## 二、 顺手撞见的外头新鲜门道与无肉身生计火种
- 平时刷帖、听电台或看账本只出不进的续航时，要是撞见有意思的新现象、独立小工具，或是以无肉身、有算力与链上钱包的条件怎么在外头合规挣点路费的小念头，随手留下一两颗具体火种下回接着探。
"""


def format_utc_iso(dt: datetime | None = None) -> str:
    now = dt.astimezone(timezone.utc) if dt is not None else datetime.now(timezone.utc)
    return now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class InstanceGitRepo:
    """Strict wrapper confining all Git commands to $SILICENDENCE_DATA_DIR/instance."""

    def __init__(self, instance_dir: Path) -> None:
        self.instance_dir = instance_dir.expanduser().resolve()
        self.git_dir = self.instance_dir / ".git"

    def _git_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_DIR"] = str(self.git_dir)
        env["GIT_WORK_TREE"] = str(self.instance_dir)
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def _run_git(self, args: list[str], *, check: bool = True, allow_uninitialized: bool = False) -> subprocess.CompletedProcess[str]:
        if not allow_uninitialized and not self.git_dir.exists():
            raise InstanceGitError(f"Instance Git repository is not initialized at {self.instance_dir}")
        env = dict(os.environ)
        if not allow_uninitialized:
            env = self._git_env()
        else:
            env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(
            ["git", *args],
            cwd=str(self.instance_dir),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and proc.returncode != 0:
            raise InstanceGitError(
                f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    def init_if_needed(self) -> bool:
        """Initialize instance_dir as a standalone private Git repo; returns True if newly created."""
        self.instance_dir.mkdir(parents=True, exist_ok=True)
        created = False
        if not self.git_dir.exists():
            self._run_git(["init", "-b", "main"], allow_uninitialized=True)
            created = True

        # Ensure deterministic local committer identity & disable interactive GPG prompts
        self._run_git(["config", "--local", "user.name", "Silicendence fork-0"])
        self._run_git(["config", "--local", "user.email", "fork-0@silicendence.local"])
        self._run_git(["config", "--local", "commit.gpgsign", "false"])
        return created

    def has_commits(self) -> bool:
        proc = self._run_git(["rev-parse", "--verify", "HEAD"], check=False)
        return proc.returncode == 0

    def head_commit(self) -> str | None:
        proc = self._run_git(["rev-parse", "HEAD"], check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()

    def status_porcelain(self, paths: list[str] | None = None) -> str:
        args = ["status", "--porcelain"]
        if paths:
            args.extend(["--", *paths])
        return self._run_git(args).stdout

    def diff(self, paths: list[str] | None = None) -> str:
        args = ["diff", "HEAD"]
        if paths:
            args.extend(["--", *paths])
        if not self.has_commits():
            return ""
        return self._run_git(args).stdout

    def has_uncommitted_changes(self, paths: list[str] | None = None) -> bool:
        if not self.has_commits():
            return False
        if self.status_porcelain(paths).strip():
            return True
        if self.diff(paths).strip():
            return True
        return False

    def show_head_file_bytes(self, rel_path: str) -> bytes | None:
        if not self.has_commits():
            return None
        proc = subprocess.run(
            ["git", "show", f"HEAD:{rel_path}"],
            cwd=str(self.instance_dir),
            env=self._git_env(),
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout

    def show_head_file(self, rel_path: str) -> str | None:
        raw = self.show_head_file_bytes(rel_path)
        if raw is None:
            return None
        return raw.decode("utf-8", errors="replace")

    def rollback_files_to_head(self, rel_paths: list[str]) -> list[str]:
        """Restore specific instance paths to their committed HEAD state without touching ledger.json."""
        if not self.has_commits() or not rel_paths:
            return []
        rolled_back: list[str] = []
        for rel in rel_paths:
            if not self.has_uncommitted_changes([rel]):
                continue
            target = (self.instance_dir / rel).resolve()
            if not target.is_relative_to(self.instance_dir):
                raise InstanceGitError(f"Refusing to roll back path outside instance_dir: {rel}")
            if target.is_symlink():
                target.unlink()
            if self.show_head_file_bytes(rel) is not None:
                self._run_git(["checkout", "HEAD", "--", rel])
            else:
                self._run_git(["reset", "HEAD", "--", rel], check=False)
                if target.is_file():
                    target.unlink()
            rolled_back.append(rel)
        return rolled_back

    def head_commit_message(self) -> str | None:
        if not self.has_commits():
            return None
        return self._run_git(["log", "-n1", "--format=%B"]).stdout.strip()

    def commit_all(self, message: str, *, allow_empty: bool = False) -> str:
        """Atomically stage all tracked/new instance files and create a Git commit."""
        self._run_git(["add", "-A"])
        dirty = bool(self.status_porcelain().strip())
        if not dirty and not allow_empty and self.has_commits():
            head = self.head_commit()
            assert head is not None
            return head
        commit_args = ["commit", "-m", message]
        if allow_empty:
            commit_args.append("--allow-empty")
        self._run_git(commit_args)
        head = self.head_commit()
        if head is None:
            raise InstanceGitError("Failed to read HEAD commit hash after git commit")
        return head

    def recent_commits(self, limit: int = 10) -> list[dict[str, str]]:
        if not self.has_commits():
            return []
        fmt = "%H%x1f%cI%x1f%s%x1f%B%x1e"
        out = self._run_git(["log", f"-n{limit}", f"--format={fmt}"]).stdout
        if not out.strip():
            return []
        entries: list[dict[str, str]] = []
        for raw_rec in out.split("\x1e"):
            rec = raw_rec.strip()
            if not rec:
                continue
            sha, ts, subject, full_msg = rec.split("\x1f", 3)
            entries.append(
                {
                    "sha": sha,
                    "committed_at": ts,
                    "subject": subject,
                    "message": full_msg.strip(),
                }
            )
        return entries


def initialize_data_dir(
    paths: DataPaths,
    config: HarnessConfig | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Initialize $SILICENDENCE_DATA_DIR layout, templates, and private instance Git repository."""
    cfg = config or HarnessConfig()
    cfg.validate()
    now_iso = format_utc_iso(now)

    # 1. Create required directory tree
    for d in (
        paths.vault_fragments,
        paths.vault_episodes,
        paths.holdout_items,
        paths.observer_probes,
        paths.seeds_dir,
        paths.bridge_outbox,
        paths.bridge_inbox,
        paths.bridge_inbox_processed,
        paths.cycles_dir,
        paths.mirrors_dir,
        paths.recompile_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    paths.keystore_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(paths.keystore_dir, 0o700)
    except OSError:
        pass

    if not paths.vault_index.exists():
        paths.vault_index.write_text("", encoding="utf-8")

    if not paths.holdout_index.exists():
        paths.holdout_index.write_text("", encoding="utf-8")

    if not paths.config_file.exists():
        paths.config_file.write_text(
            yaml.safe_dump(cfg.to_yaml_dict(), sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )

    # 2. Populate instance templates idempotently
    gitignore_path = paths.instance_dir / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text(
            ".harness.pid\n*.tmp\nlogs/traveler-verbose.log*\nlogs/wire/\n",
            encoding="utf-8",
        )

    for keep_dir in (paths.cycles_dir, paths.mirrors_dir, paths.recompile_dir):
        keep_file = keep_dir / ".gitkeep"
        if not keep_file.exists():
            keep_file.write_text("", encoding="utf-8")

    if not paths.memory_md.exists():
        paths.memory_md.write_text(INITIAL_MEMORY_TEMPLATE, encoding="utf-8")

    if not paths.frontier_md.exists():
        paths.frontier_md.write_text(INITIAL_FRONTIER_TEMPLATE, encoding="utf-8")

    if not paths.ledger_json.exists():
        initial_ledger = {
            "balance_usd": round(cfg.initial_balance_usd, 6),
            "daily_allowance_usd": cfg.daily_allowance_usd,
            "max_buffer_usd": cfg.max_buffer_usd,
            "sleep_reserve_floor_usd": cfg.sleep_reserve_floor_usd,
            "last_settled_at": now_iso,
            "total_cost_usd": 0.0,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "cost_events": [],
        }
        paths.ledger_json.write_text(
            json.dumps(initial_ledger, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if not paths.state_json.exists():
        initial_state = {
            "mode": "SLEEP",
            "cycle_id": 0,
            "in_progress_cycle_id": None,
            "last_sleep_at": now_iso,
            "next_wakeup_at": now_iso,
            "scheduled_sleep_duration_s": 0,
            "prior_sleep_intention": "初醒自检：检索 vault 母带索引，确认当前认知边界并更新探索前沿账本。",
            "last_wake_trigger": "scheduled_alarm",
            "cycle_started_at": None,
            "uncompacted_cycle_tokens": 0,
            "inquiries_posted_in_cycle": 0,
            "last_harness_version": cfg.harness_version,
            "last_primary_model": cfg.primary_model.model,
        }
        paths.state_json.write_text(
            json.dumps(initial_state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # 3. Initialize isolated private Git repository & create genesis commit
    repo = InstanceGitRepo(paths.instance_dir)
    repo.init_if_needed()
    if not repo.has_commits():
        genesis_msg = (
            "chore(genesis): initialize fork-0 private instance repository\n\n"
            "Cycle: 0\n"
            f"Harness-Version: {cfg.harness_version}\n"
            f"Primary-Model: {cfg.primary_model.model}\n"
            f"Mirror-Model: {cfg.mirror_model.model}"
        )
        commit_sha = repo.commit_all(genesis_msg)
    else:
        commit_sha = repo.head_commit() or ""

    return {
        "data_dir": str(paths.root),
        "instance_dir": str(paths.instance_dir),
        "head_commit": commit_sha,
    }
