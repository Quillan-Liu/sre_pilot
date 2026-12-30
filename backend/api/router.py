"""API 路由汇总：把 v1 的认证路由与租户/用户管理路由挂到 /api/v1 前缀下。

输入：无。
输出：api_router（以及兼容别名 router），供 main.py 注册到 FastAPI 应用。
"""

from fastapi import APIRouter

from backend.api.v1 import auth, management

# 所有 v1 接口共享 /api/v1 前缀；各子路由模块自带自身前缀和标签。
api_router = APIRouter(prefix="/api/v1")
# 认证路由（/api/v1/auth/...）与平台/租户管理路由（/api/v1/platform/...、/api/v1/tenants/...）。
api_router.include_router(auth.router)
api_router.include_router(management.router)
# 兼容别名：main.py 和其他调用方可选择 api_router 或 router 任一名称导入。
router = api_router
