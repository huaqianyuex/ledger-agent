"""pytest 全局夹具

- 把 fast_backend 根目录加入 sys.path（测试包导入用）；
- 在导入任何应用模块前设置安全校验所需的环境变量
  （config.settings 在 import 时即校验 JWT_SECRET）。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["JWT_SECRET"] = "unit-test-secret-key-0123456789abcdef"
os.environ["JWT_SECRET_INSECURE_OK"] = "1"
# RAG 向量后端在测试里强制 memory：.env 可能已切到 chroma（持久化到 data/chroma），
# 而 reset_store() 只丢弃进程内单例、不删磁盘数据 —— 用例之间会通过持久化目录互相
# 污染，跑完全量测试还会在仓库里留下 data/chroma 垃圾。用强制赋值而非 setdefault，
# 保证任何环境下测试都不碰真实向量库。
# 注：config.settings 里是 load_dotenv()（override=False），不会覆盖这里设的值。
os.environ["RAG_BACKEND"] = "memory"
os.environ.setdefault("DATABASE_URL", "mysql+aiomysql://root:root@127.0.0.1:3306/unit_test?charset=utf8mb4")
# 限流后端强制进程内：utils/throttle 工厂在导入期按 REDIS_URL 决定 Redis/进程内，
# 开发者本机 .env 若配了 REDIS_URL，测试会拿到 Redis 限流器——既连不上真实
# Redis（fail-open 后限流形同虚设），又会让 conftest 清 _hits/_buckets 的隔离
# 失效。强制留空保证用例全程走进程内实现；Redis 后端本身由
# tests/test_throttle_redis.py 用假 Redis 单独覆盖。
os.environ["REDIS_URL"] = ""
# 模拟收银台默认关闭（config.settings 在 import 时读取该开关）；测试用例要覆盖
# mock-pay 的成功/失败路径，故在此显式打开——生产默认 false 的行为由
# tests/test_recharge.py::TestMockPaySwitch 用 monkeypatch 单独断言。
os.environ.setdefault("RECHARGE_MOCK_PAY_ENABLED", "true")
# AI 灰度开关在测试里一律关闭：.env 可能已按上线清单开启（KB/PROFILE），
# 而用例里大量断言「开关关闭不注入 / 定时任务未启用」。强制赋值让测试与
# 开发者本机配置彻底解耦；需要开的分支由用例自己 monkeypatch。
os.environ["KB_INJECT_ENABLED"] = "false"
os.environ["PROFILE_INJECT_ENABLED"] = "false"
os.environ["PROFILE_JOB_ENABLED"] = "false"
os.environ["RAG_FAQ_DUAL_WRITE_ENABLED"] = "false"
os.environ["RAG_FAQ_READ_ENABLED"] = "false"
os.environ["RAG_FAQ_SHADOW_ENABLED"] = "false"


@pytest.fixture(autouse=True)
def _reset_in_memory_throttles():
    """用例间隔离：登录限流/语音限流/AI 并发槽/充值防刷是进程内存态，
    多个用例共用同一 test client IP，不清理会互相污染出假 429/锁死。"""
    def _clear():
        from utils import ai_concurrency, throttle
        throttle.login_throttle._buckets.clear()
        throttle.login_throttle._locked.clear()
        throttle.login_ip_throttle._buckets.clear()
        throttle.login_ip_throttle._locked.clear()
        throttle.login_user_throttle._buckets.clear()
        throttle.login_user_throttle._locked.clear()
        throttle.voice_rate_limiter._hits.clear()
        ai_concurrency._slots.clear()
        # AI 路由模块级滑动窗口限流器（FAQ 检索 P0-4 / 语音转写 P1-7 /
        # 记账预览限流）也是进程内存态，同一测试用户会跨用例累计命中，
        # 不清理会让后续用例出现假 429。
        from routers import ai as ai_router
        from services import ai_support as ai_support_service
        from services import bookkeeping as bk_service
        ai_support_service.faq_search_rate_limiter._hits.clear()
        ai_router.voice_rate_limiter._hits.clear()
        ai_router.voice_rate_limiter_member._hits.clear()
        bk_service.bookkeeping_preview_rate_limiter._hits.clear()
        # 记账预览结果缓存同样是进程内存态：不清理会让上一个用例的预览结果被
        # 下一个用例的确认请求命中，出现「确认没调 LLM」的假通过。
        bk_service.bookkeeping_preview_cache.clear()
        # 充值模块：创建频率限流 + 支付失败冷却（crud.recharge 模块级单例）
        from crud import recharge as recharge_crud
        recharge_crud.create_rate_limiter._hits.clear()
        recharge_crud.pay_fail_throttle._buckets.clear()
        recharge_crud.pay_fail_throttle._locked.clear()
        # 会员模块：兑换码核销限流（routers.membership 模块级单例）
        from services import membership as membership_service
        membership_service.redeem_rate_limiter._hits.clear()
        # 统计模块：CSV 导出限流（routers.statistics 模块级单例，P1）
        from routers import statistics as statistics_router
        statistics_router.export_rate_limiter._hits.clear()
        # 注册限流（routers.user 模块级单例，3 次/小时/IP）：测试用的是同一
        # test client IP，不清理会让第 4 个用例开始出现假 429。
        from services import user as user_service
        user_service.register_rate_limiter._hits.clear()
        # 头像上传限流（同上）
        user_service.avatar_rate_limiter._hits.clear()

    _clear()
    yield
    _clear()
