"""Docker-Assistant 统一入口：镜像加速 + 容器更新。"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlmodel import Session, select

from app import APP_INFO
from app.config import config
from app.core import log_handler
from app.db import create_db_and_tables, engine, upgrade_db, ProxyNode
from app.routers import proxy as proxy_router
from app.routers import web as web_router
from app import proxy_manager, updater_service

# ========== 日志配置 ==========
handlers = [logging.StreamHandler()]
try:
    os.makedirs(os.path.dirname(config.logging.file) or "data", exist_ok=True)
    handlers.append(
        RotatingFileHandler(
            config.logging.file,
            maxBytes=config.logging.max_bytes,
            backupCount=config.logging.backup_count,
            encoding="utf-8",
        )
    )
except Exception:
    pass

logging.basicConfig(
    level=getattr(logging, config.logging.level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=handlers,
)

# 把内存环形缓冲 log_handler 挂到 root logger（运行日志标签页用）
logging.getLogger().addHandler(log_handler)


class _AccessLogFilter(logging.Filter):
    _SUPPRESS_PATHS = ("/api/tasks/status", "/api/updater/containers", "/api/updater/results")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(p in msg for p in self._SUPPRESS_PATHS)


_third_level = getattr(
    logging,
    str(config.logging.third_party_level).upper(),
    logging.WARNING,
)
for _noisy_logger in ("httpx", "httpcore", "apscheduler", "uvicorn.access"):
    logging.getLogger(_noisy_logger).setLevel(_third_level)
logging.getLogger("uvicorn.access").addFilter(_AccessLogFilter())

logger = logging.getLogger("dockerassistant")

scheduler = AsyncIOScheduler()
_bg_task: asyncio.Task | None = None


def _get_node_count() -> int:
    with Session(engine) as session:
        return len(session.exec(select(ProxyNode)).all())


async def _background_startup():
    """
    后台执行首次拉取、在线检测、速度测试、容器检测，不阻塞 Web 页面启动。

    所有初始任务都按各自周期判断，未超过周期则跳过：
      - 节点拉取：数据库为空时才拉取
      - 在线检测：should_run_health_check()
      - 速度测试：should_run_speed_test()
      - 容器检测：should_run_check()
    """
    try:
        # ---------- 首次节点拉取（仅数据库为空时） ----------
        node_count = _get_node_count()
        if node_count == 0:
            if config.auto_fetch.enabled:
                logger.info("数据库无节点，执行首次节点拉取...")
                try:
                    added = await proxy_manager.fetch_and_update_proxies()
                    logger.info(f"首次节点拉取完成，新增 {added} 个节点")
                except Exception as e:
                    logger.error(f"首次节点拉取失败: {e}")
            else:
                logger.warning("数据库无节点，但 auto_fetch.enabled=false，跳过拉取")
        else:
            logger.info(f"数据库已有 {node_count} 个节点，跳过首次拉取")

        # ---------- 初始在线检测 ----------
        if proxy_manager.should_run_health_check():
            logger.info("满足检测条件，执行在线检测...")
            try:
                await proxy_manager.run_health_check()
            except Exception as e:
                logger.error(f"在线检测失败: {e}")
        else:
            logger.info(f"距上次在线检测未超过 {config.health_check.interval_minutes} 分钟，跳过初始检测")

        # ---------- 初始速度测试 ----------
        if config.speed_test.enabled:
            if proxy_manager.should_run_speed_test():
                logger.info("满足测速条件，执行速度测试...")
                try:
                    await proxy_manager.run_speed_test()
                except Exception as e:
                    logger.error(f"速度测试失败: {e}")
            else:
                logger.info(f"距上次速度测试未超过 {config.speed_test.interval_minutes} 分钟，跳过初始速度测试")
        else:
            logger.info("速度测试已禁用，跳过初始速度测试")

        # ---------- 初始容器检测（按上次检测时间判断） ----------
        if config.updater.enabled:
            if updater_service.should_run_check():
                logger.info("满足检测条件，执行初始容器检查...")
                try:
                    await updater_service.run_check_all()
                except Exception as e:
                    logger.error(f"初始容器检查失败: {e}")
            else:
                logger.info(f"距上次容器检测未超过 {config.updater.check_interval_minutes} 分钟，跳过初始容器检查")
        else:
            logger.info("容器更新已禁用，跳过初始容器检查")

    except asyncio.CancelledError:
        logger.info("后台初始化任务被取消")
        raise
    except Exception as e:
        logger.error(f"后台初始化任务异常: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bg_task

    logger.info("=" * 60)
    logger.info(
        "  %s  %s  %s",
        APP_INFO["name"],
        APP_INFO["tagline"],
        APP_INFO["display_version"],
    )
    logger.info("=" * 60)

    # 1. 初始化数据库
    logger.info("初始化数据库...")
    create_db_and_tables()
    upgrade_db()

    # 2. 加载自定义节点
    logger.info("加载配置中的自定义节点...")
    proxy_manager.init_proxies()

    # 3. 恢复容器检测状态（last_check_time + 上次检测结果）
    logger.info("恢复容器检测状态...")
    try:
        updater_service._load_state()
    except Exception as e:
        logger.warning(f"恢复容器检测状态失败: {e}")

    # 4. 启动定时任务调度器
    logger.info("启动定时任务调度器...")

    if config.auto_fetch.enabled:
        scheduler.add_job(
            proxy_manager.fetch_and_update_proxies,
            "interval",
            minutes=config.auto_fetch.interval_minutes,
            id="auto_fetch",
            replace_existing=True,
        )
    scheduler.add_job(
        proxy_manager.run_health_check,
        "interval",
        minutes=config.health_check.interval_minutes,
        id="health_check",
        replace_existing=True,
    )
    if config.speed_test.enabled:
        scheduler.add_job(
            proxy_manager.run_speed_test,
            "interval",
            minutes=config.speed_test.interval_minutes,
            id="speed_test",
            replace_existing=True,
        )
    scheduler.add_job(
        proxy_manager.cleanup_caches,
        "interval",
        minutes=10,
        id="cleanup_caches",
        replace_existing=True,
    )

    if config.updater.enabled:
        scheduler.add_job(
            updater_service.run_check_all,
            "interval",
            minutes=config.updater.check_interval_minutes,
            id="updater_check",
            replace_existing=True,
        )
        scheduler.add_job(
            updater_service.run_log_cleanup,
            "interval",
            minutes=60,
            id="updater_log_cleanup",
            replace_existing=True,
        )

    scheduler.start()

    # 5. 后台执行初始化（不阻塞服务启动）
    _bg_task = asyncio.create_task(_background_startup())

    logger.info("服务已就绪，Web 页面可访问")
    logger.info("  - 主页:  http://<host>:%d/", config.server.port)
    logger.info("  - 代理:  http://<host>:%d/v2/", config.server.port)

    yield

    logger.info("关闭调度器...")
    if _bg_task and not _bg_task.done():
        _bg_task.cancel()
        try:
            await _bg_task
        except (asyncio.CancelledError, Exception):
            pass
    scheduler.shutdown()


app = FastAPI(
    title=APP_INFO["name"],
    description=f"{APP_INFO['tagline']} —— 镜像代理加速 + 容器镜像更新一体化平台",
    version=APP_INFO["version"],
    lifespan=lifespan,
)

# 静态资源（logo / favicon 等）
app.mount("/static", StaticFiles(directory="app/static"), name="static")

app.include_router(web_router.router)
app.include_router(proxy_router.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=config.server.host,
        port=config.server.port,
        reload=config.server.debug,
        workers=1,
    )
