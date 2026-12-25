"""跑批调度 + 单写者锁 + 崩溃恢复（Task 45）。

桌面程序的常驻职责（spec.md「目标岗位与触发场景」）：托盘常驻，按调度
（月结日 + 手动）触发取数 → 后台跑检测批 → 产出待核查队列 → 托盘气泡
提示「本轮 N 条待确认」。状态存本地 SQLite（:mod:`energy_detect.ledger`）。

三条纪律（plan.md §6 风险表「托盘常驻与后台 worker 写坏台账」的缓解）：

1. **单写者锁**：同一台机器只允许一个写者进程——锁文件
   ``user_data_dir()/.writer.lock`` 记 pid + 启动时间；第二个实例
   :meth:`SingleWriterLock.acquire` 抛 :class:`WriterLockBusy`（提示含持有者
   pid，「已有实例在运行（pid N），本实例退出」），干净退出而不是并发写坏
   台账。跑批写入本身走 SQLite 事务（``Ledger._write``）。
2. **同批一致**：桌面入口（直接调 :func:`run_kernel_batch`）与后台 worker
   （:meth:`BatchScheduler.trigger_now`）**跑同一个函数**——同一份数据两条
   触发路径的判定落库逐条一致（tests/test_scheduler.py 守住）。
3. **崩溃恢复**：:func:`recover_interrupted_batches` 启动时扫描 ``batch_run``
   表遗留的 ``running`` 中间态并标 ``interrupted``——**不把中间态当完成态**。
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

from .config import AppConfig, load_app_config, user_data_dir
from .ingest.base import (
    CHANNEL_FILE,
    FetchResult,
    MeterReadingAdapter,
    PartialResult,
)
from .ingest.file_adapter import FileMeterReadingAdapter, group_by_meter
from .ledger import Ledger
from .models import CN_TZ, MeterReading
from .observability import RunSummary, StructuredLogger, summarize_batch
from .verdict.kernel import KernelAssessment, assess_case

__all__ = [
    "BatchRunResult",
    "BatchScheduler",
    "SingleWriterLock",
    "WriterLockBusy",
    "acquire_single_writer",
    "recover_interrupted_batches",
    "run_kernel_batch",
]


# ---------------------------------------------------------------------------
# 跑批管线：取数 → 分组 → 内核判定 → 落库 → 运行摘要
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchRunResult:
    """一次跑批的完整结果（桌面入口与 worker 两条触发路径共用同一结构）。"""

    batch_id: str
    summary: RunSummary
    assessments: tuple[KernelAssessment, ...] = ()
    #: 单表计失败清单 ``(meter_id, 错误摘要)``——失败不中断整批（plan.md 失败恢复）
    failures: tuple[tuple[str, str], ...] = ()
    #: 本批目标期间（空 = 不过滤，各表计按最新一期判定）
    period: str = ""
    trigger: str = "manual"
    source: str = ""
    #: 执行批次的线程标识（0 = 调用线程自身）；worker 路径 != 主线程标识
    worker_ident: int = 0


def _new_batch_id(now: datetime) -> str:
    """内部批次号：时间前缀可排序 + uuid 后缀防碰撞（不对外的业务单号）。"""
    return f"batch-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"


def _resolve_settings(
    threshold: float | None,
    min_periods: int | None,
    config: AppConfig | None,
) -> tuple[float, int]:
    """阈值缺省从 config.toml [thresholds] 读（显式传参优先，测试可压低期数）。"""
    cfg = config if config is not None else load_app_config()
    th = threshold if threshold is not None else cfg.thresholds.deviation_ratio
    mp = min_periods if min_periods is not None else cfg.thresholds.min_history_periods
    return float(th), int(mp)


def _ingest(
    source: str | Path | MeterReadingAdapter | None,
    *,
    period: str | None,
    readings: Sequence[MeterReading] | None,
) -> tuple[list[MeterReading], list[Any], str]:
    """入站取数：传入 readings 优先；否则走 adapter 协议或文件投递。

    返回 ``(readings, rejected_rows, channel)``。部分成功（``partial=True``）
    的取数结果**不得写入台账**（ingest.base 纪律），直接抛
    :class:`~energy_detect.ingest.base.PartialResult`。

    期间口径：

    - **文件投递读全量**——抄表工作簿里带着往前几个月的历史，基线要靠它算；
      ``period`` 的过滤在 :func:`run_kernel_batch` 里**按表计**做（见下），
      不在取数层把历史切掉（切掉历史 = 整批判不出，正是本函数要避免的）；
    - **adapter 协议对象**（HTTP / SQL 视图等远端取数）按 ``fetch(period)``
      调用，远端是否带历史窗口由 adapter 实现负责；
    - 传入 ``readings`` 时原样使用（预取数路径，同样按表计切期间）。
    """
    if readings is not None:
        items = list(readings)
        return items, [], "manual"
    if source is None:
        raise ValueError("run_kernel_batch 需要 source（文件路径或 adapter）或 readings 之一")
    if hasattr(source, "fetch"):
        result: FetchResult = source.fetch(period or "")  # type: ignore[union-attr]
    else:
        result = FileMeterReadingAdapter(Path(source)).fetch("")
    if getattr(result, "partial", False):
        raise PartialResult("仅取回部分数据，本批不完整，不得写入台账")
    return list(result.readings), list(result.rejected_rows), (result.channel or CHANNEL_FILE)


def run_kernel_batch(
    source: str | Path | MeterReadingAdapter | None = None,
    *,
    ledger: Ledger,
    period: str | None = None,
    readings: Sequence[MeterReading] | None = None,
    threshold: float | None = None,
    min_periods: int | None = None,
    trigger: str = "manual",
    logger: StructuredLogger | None = None,
    batch_id: str | None = None,
) -> BatchRunResult:
    """跑一批内核判定：取数 → 按表计分组 → 逐表计 ``assess_case`` → 落库 → 摘要。

    **桌面入口与 worker 两条触发路径跑的就是本函数**——结果一致性由结构保证
    （tests/test_scheduler.py 用同一份样例对拍两条路径）。

    批次生命周期（崩溃恢复的地基）：

    1. 开始时 :meth:`Ledger.start_batch` 写一条 ``running`` 记录（事务）；
    2. 结束时 :meth:`Ledger.finish_batch` 写 ``completed``（正常）或
       ``interrupted``（整批异常）——中间态绝不会被当作完成态；
    3. 进程死亡遗留的 ``running`` 由 :func:`recover_interrupted_batches`
       在下次启动时标 ``interrupted``。

    单表计检测失败**不中断整批**（计入 ``failures`` 与摘要 ``failed_count``，
    沿用源产品 ``run()`` 逐项 try/except 纪律）；取数失败 / 写库失败等整批
    异常则标 ``interrupted`` 后原样抛出。
    """
    started_at = datetime.now(CN_TZ)
    bid = batch_id or _new_batch_id(started_at)
    threshold, min_periods = _resolve_settings(threshold, min_periods, None)

    # 1) 先写 running 中间态（事务）：此后任何时点进程死亡都可被恢复识别
    ledger.start_batch(bid, readings_count=0, trigger=trigger)
    if logger is not None:
        logger.info("scheduler", "batch_started", batch_id=bid, trigger=trigger,
                    source=str(source) if source is not None else "readings",
                    period=period or "")

    try:
        # 2) 入站取数
        items, rejected, channel = _ingest(source, period=period, readings=readings)
        ledger.upsert_readings(items, channel=channel)

        # 3) 按表计分组 → 内核判定 → 落库
        grouped = group_by_meter(items)
        schedules = ledger.query_schedules()
        assessments: list[KernelAssessment] = []
        failures: list[tuple[str, str]] = []
        skipped = 0
        for meter_id, meter_readings in sorted(grouped.items()):
            if period:
                # 按表计切期间：本期读数必须存在；历史（cutoff 之前的读数）
                # 一并给内核算基线——取数层不切期间，否则基线被切掉整批判不出
                target = [r for r in meter_readings if r.period == period]
                if not target:
                    skipped += 1
                    continue
                cutoff = max(r.read_ts for r in target)
                meter_readings = [r for r in meter_readings if r.read_ts <= cutoff]
            try:
                assessment = assess_case(
                    meter_readings,
                    schedules=schedules,
                    changes=ledger.query_meter_changes(meter_id),
                    threshold=threshold,
                    min_periods=min_periods,
                    ledger=ledger,
                )
            except Exception as exc:  # noqa: BLE001——单表计失败不中断整批
                failures.append((meter_id, f"{type(exc).__name__}: {exc}"))
                if logger is not None:
                    logger.error("scheduler", "meter_failed", batch_id=bid,
                                 meter_id=meter_id, error=str(exc))
                continue
            ledger.save_verdict(assessment.to_verdict())
            assessments.append(assessment)

        # 4) 运行摘要（observability.RunSummary：耗时/判定/拒判/坏表/失败/fallback）
        finished_at = datetime.now(CN_TZ)
        outcome_counts: dict[str, int] = {}
        for assessment in assessments:
            outcome_counts[assessment.outcome] = outcome_counts.get(assessment.outcome, 0) + 1
        fallback_count = sum(
            1 for a in assessments if "fallback" in (a.basis or "")
        )
        notes = [
            f"trigger={trigger}",
            f"channel={channel}",
            f"readings={len(items)}",
            f"rejected_rows={len(rejected)}",
        ]
        if period:
            notes.append(f"period={period}")
        if failures:
            notes.append("failed_meters=" + ",".join(m for m, _ in failures))
        if skipped:
            notes.append(f"skipped_meters={skipped}")
        summary = summarize_batch(
            bid,
            started_at,
            finished_at,
            readings_count=len(items),
            rejected_rows_count=len(rejected),
            anomaly_count=outcome_counts.get("anomaly", 0),
            normal_count=outcome_counts.get("normal", 0),
            abstained_count=outcome_counts.get("abstained", 0),
            fault_count=outcome_counts.get("known_fault", 0),
            failed_count=len(failures),
            fallback_count=fallback_count,
            notes=tuple(notes),
        )

        # 5) 终态 completed（事务）：摘要落 batch_run.summary_json
        ledger.finish_batch(
            bid,
            status="completed",
            readings_count=len(items),
            verdict_count=len(assessments),
            summary=summary.to_dict(),
        )
        if logger is not None:
            logger.info("scheduler", "batch_finished", batch_id=bid,
                        **{k: v for k, v in summary.to_dict().items()
                           if k in ("duration_s", "verdict_count", "anomaly_count",
                                    "abstained_count", "fault_count", "failed_count",
                                    "fallback_count")})
        return BatchRunResult(
            batch_id=bid,
            summary=summary,
            assessments=tuple(assessments),
            failures=tuple(failures),
            period=period or "",
            trigger=trigger,
            source=str(source) if source is not None else "",
            worker_ident=threading.get_ident(),
        )
    except Exception as exc:
        # 整批异常：终态 interrupted（不是 completed），异常原样上抛
        ledger.finish_batch(
            bid,
            status="interrupted",
            summary={"error": f"{type(exc).__name__}: {exc}", "trigger": trigger},
        )
        if logger is not None:
            logger.error("scheduler", "batch_failed", batch_id=bid,
                         error_code=getattr(exc, "error_code", ""), error=str(exc))
        raise


# ---------------------------------------------------------------------------
# 单写者锁：同一台机器只允许一个写者进程
# ---------------------------------------------------------------------------


class WriterLockBusy(RuntimeError):
    """单写者锁被另一存活进程持有——第二个实例应据此明确提示并退出。"""

    def __init__(
        self,
        message: str,
        *,
        pid: int = 0,
        started_at: str = "",
        path: str = "",
    ) -> None:
        super().__init__(message)
        self.pid = pid
        self.started_at = started_at
        self.path = path


def _pid_alive(pid: int) -> bool:
    """进程是否存活（不引第三方依赖：Windows 走 OpenProcess，POSIX 走 kill 0）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:  # noqa: BLE001——探测失败按不存活处理（宁抢死锁不误拒）
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 存在但无权限 → 视为存活
    except OSError:
        return False


def _hostname() -> str:
    try:
        import socket

        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return ""


class SingleWriterLock:
    """跨进程单写者锁（锁文件方案，落在用户数据目录）。

    锁文件 ``.writer.lock`` 内容为 JSON：``{"pid", "token", "started_at",
    "host"}``。获取用 ``O_CREAT | O_EXCL`` 原子建文件：

    - 建文件成功 → 持有（写入本进程 pid 与启动时间）；
    - 文件已存在且持有者 pid **存活** → 抛 :class:`WriterLockBusy`，提示
      「已有实例在运行（pid N），本实例退出」——**不是并发写坏台账**；
    - 持有者 pid 已死，或文件为空/不可解析（崩溃半写态）→ 删除锁文件重试
      （陈旧锁回收）。

    释放时校验 ``token``，防止误删别的实例重新抢到的锁。上下文管理器可用::

        with SingleWriterLock() as lock:   # 抢不到抛 WriterLockBusy
            ...
    """

    LOCK_FILENAME = ".writer.lock"

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (
            Path(path) if path is not None else user_data_dir() / self.LOCK_FILENAME
        )
        self._token = uuid.uuid4().hex
        self._held = False

    @property
    def held(self) -> bool:
        """本实例当前是否持有锁。"""
        return self._held

    def holder_info(self) -> dict[str, Any] | None:
        """读锁文件的持有者信息；文件不存在 / 为空 / 不可解析时返回 None。"""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        raw = raw.strip()
        if not raw:
            return None
        try:
            info = json.loads(raw)
        except ValueError:
            return None
        return info if isinstance(info, dict) else None

    def acquire(self) -> "SingleWriterLock":
        """获取锁；被存活实例持有时抛 :class:`WriterLockBusy`（提示含持有者 pid）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = self.holder_info()
                pid = int(info.get("pid", 0) or 0) if info else 0
                started_at = str(info.get("started_at", "")) if info else ""
                if info and pid > 0 and _pid_alive(pid):
                    raise WriterLockBusy(
                        f"已有实例在运行（pid {pid}"
                        f"{f'，启动于 {started_at}' if started_at else ''}），本实例退出"
                        f"——单写者锁防止并发跑批写坏台账（锁文件 {self.path}）",
                        pid=pid,
                        started_at=started_at,
                        path=str(self.path),
                    )
                # 陈旧锁：持有者进程已死，或文件为空/半写 → 回收后重试一次
                try:
                    self.path.unlink()
                except OSError:
                    raise WriterLockBusy(
                        f"锁文件存在且无法回收（{self.path}），请确认没有实例在运行后重试",
                        pid=pid,
                        started_at=started_at,
                        path=str(self.path),
                    )
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "token": self._token,
                        "started_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
                        "host": _hostname(),
                    },
                    fh,
                    ensure_ascii=False,
                )
            self._held = True
            return self
        raise WriterLockBusy(
            f"单写者锁获取失败（锁文件 {self.path} 反复被占），本实例退出",
            path=str(self.path),
        )

    def release(self) -> None:
        """释放锁（仅当锁文件仍是本实例所写；否则不动别人的锁）。"""
        if not self._held:
            return
        self._held = False
        info = self.holder_info()
        if info is None or info.get("token") != self._token:
            return
        try:
            self.path.unlink()
        except OSError:
            pass

    def __enter__(self) -> "SingleWriterLock":
        return self.acquire()

    def __exit__(self, *exc: object) -> bool:
        self.release()
        return False


def acquire_single_writer(path: str | Path | None = None) -> SingleWriterLock:
    """桌面进程启动入口用的便捷函数：抢单写者锁，抢不到抛 :class:`WriterLockBusy`。"""
    return SingleWriterLock(path).acquire()


# ---------------------------------------------------------------------------
# 崩溃恢复：启动时把遗留的 running 中间态标 interrupted
# ---------------------------------------------------------------------------


def recover_interrupted_batches(ledger: Ledger) -> list[str]:
    """启动崩溃恢复：把 ``batch_run`` 表遗留的 ``running`` 批次标 ``interrupted``。

    在进程启动时调用（:class:`BatchScheduler` 构造即调，且先于任何批次触发）：
    此时本进程尚未开始任何批次，表里的 ``running`` 记录只可能是已死进程留下的
    孤儿——**中间态不当完成态**，待核查队列与托盘提示只认实际落库的判定。

    ``completed`` 批次不动；重复恢复幂等（已 ``interrupted`` 的行不再改写、
    不再重复写审计）。返回本次被恢复的 batch_id 清单，每批留一条审计。
    """
    leftovers = ledger.list_batches(status="running")
    recovered: list[str] = []
    for row in leftovers:
        batch_id = str(row.get("batch_id", ""))
        if not batch_id:
            continue
        if ledger.interrupt_batch(
            batch_id,
            reason=f"启动恢复：批次 {batch_id} 中断于 running 态（进程已死或未完成），不得当完成态",
        ):
            recovered.append(batch_id)
    return recovered


# ---------------------------------------------------------------------------
# 调度器：月结日 + 手动触发，后台 worker 线程跑批
# ---------------------------------------------------------------------------


@dataclass
class _BatchJob:
    """一次触发请求（worker 队列元素）。"""

    source: Any = None
    period: str | None = None
    trigger: str = "manual"
    done: threading.Event = field(default_factory=threading.Event)
    result: list = field(default_factory=list)
    error: list = field(default_factory=list)


class BatchScheduler:
    """月结日 + 手动触发；后台 worker 线程执行跑批，与窗口共享同一批结果。

    - :meth:`should_trigger_today`：月结日判定（config ``[schedule]`` 的
      ``enabled`` 与 ``monthly_closing_day``）；
    - :meth:`trigger_now`：手动触发（托盘「立即跑批」入口）。批次在 worker
      线程执行 :func:`run_kernel_batch`——**与桌面入口直接调用是同一个函数**，
      同批结果一致由结构保证；
    - :meth:`start` / :meth:`stop`：常驻调度（轮询线程按月结日触发，每天至多一次）；
    - 结果**存台账**（``batch_run`` + ``verdict`` + 审计链）**也存内存**
      （``last_result`` / ``last_summary``），窗口与托盘读同一份。
    """

    def __init__(
        self,
        *,
        ledger: Ledger,
        source: str | Path | MeterReadingAdapter | None = None,
        config: AppConfig | None = None,
        logger: StructuredLogger | None = None,
        threshold: float | None = None,
        min_periods: int | None = None,
        poll_interval_s: float = 60.0,
        auto_recover: bool = True,
    ) -> None:
        self.ledger = ledger
        self.source = source
        self.config = config if config is not None else load_app_config()
        self.logger = logger
        self.threshold = threshold
        self.min_periods = min_periods
        self.poll_interval_s = max(1.0, float(poll_interval_s))
        self._jobs: "queue.Queue[_BatchJob]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        #: 内存最近批次（窗口与托盘共享）
        self.last_result: BatchRunResult | None = None
        self.last_summary: RunSummary | None = None
        #: 最近一次批次失败原因（空串 = 无失败）
        self.last_error: str = ""
        #: 构造时崩溃恢复标掉的遗留批次
        self.recovered_batches: list[str] = []
        self._last_scheduled_day: str = ""
        if auto_recover:
            self.recovered_batches = recover_interrupted_batches(ledger)

    # ------------------------------------------------------------ 调度判定

    def should_trigger_today(self, today: date | None = None) -> bool:
        """月结日调度判定：给定日期是否触发跑批。

        口径：``schedule.enabled`` 为真且 ``today.day == monthly_closing_day``。
        月结日当月不存在（如配置 31 而当月只有 30 天）自然不触发——日相等
        判定天然覆盖，不需要日历表。
        """
        schedule = self.config.schedule
        if not schedule.enabled:
            return False
        day = schedule.monthly_closing_day
        if day < 1 or day > 31:
            return False
        target = today if today is not None else datetime.now(CN_TZ).date()
        return target.day == day

    # ------------------------------------------------------------ 触发

    def trigger_now(
        self,
        source: str | Path | MeterReadingAdapter | None = None,
        *,
        period: str | None = None,
        trigger: str = "manual",
        wait: bool = True,
        timeout: float | None = None,
    ) -> BatchRunResult | None:
        """手动触发跑批（托盘「立即跑批」与运维入口）。

        批次交给后台 worker 线程执行（不在调用线程跑）；``wait=True`` 阻塞到
        本批结束并返回 :class:`BatchRunResult`（批次失败时抛出该批异常），
        ``wait=False`` 立即返回（结果稍后可从 ``last_result`` 读）。
        """
        job = _BatchJob(
            source=source if source is not None else self.source,
            period=period,
            trigger=trigger,
        )
        self._ensure_worker()
        self._jobs.put(job)
        if not wait:
            return None
        if not job.done.wait(timeout):
            raise TimeoutError(
                f"批次（trigger={trigger}）等待超时（{timeout}s），worker 可能卡死"
            )
        if job.error:
            raise job.error[0]
        return job.result[0] if job.result else None

    def _ensure_worker(self) -> None:
        with self._state_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop, name="energy-batch-worker", daemon=True
                )
                self._worker.start()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            self._run_job(job)

    def _run_job(self, job: _BatchJob) -> None:
        try:
            result = run_kernel_batch(
                job.source,
                ledger=self.ledger,
                period=job.period,
                trigger=job.trigger,
                threshold=self.threshold,
                min_periods=self.min_periods,
                logger=self.logger,
            )
            job.result.append(result)
            with self._state_lock:
                self.last_result = result
                self.last_summary = result.summary
                self.last_error = ""
        except Exception as exc:  # noqa: BLE001——worker 不能因单批失败而死
            job.error.append(exc)
            with self._state_lock:
                self.last_error = f"{type(exc).__name__}: {exc}"
        finally:
            job.done.set()

    # ------------------------------------------------------------ 常驻

    def start(self) -> None:
        """启动常驻：worker 线程 + 调度轮询线程（每轮查一次月结日）。"""
        self._ensure_worker()
        with self._state_lock:
            if self._poll_thread is None or not self._poll_thread.is_alive():
                self._poll_thread = threading.Thread(
                    target=self._poll_loop, name="energy-schedule-poll", daemon=True
                )
                self._poll_thread.start()

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            today = datetime.now(CN_TZ).date()
            key = today.isoformat()
            if self.should_trigger_today(today) and self._last_scheduled_day != key:
                self._last_scheduled_day = key
                self.trigger_now(trigger="schedule", wait=False)
            self._stop.wait(self.poll_interval_s)

    def stop(self, timeout: float = 5.0) -> None:
        """停止常驻调度（至多等当前批次 ``timeout`` 秒收尾）。"""
        self._stop.set()
        for thread in (self._poll_thread, self._worker):
            if thread is not None and thread.is_alive():
                thread.join(timeout=timeout)
