"""
PostgreSQL Storage Adapter - PostgreSQL 数据库存储适配器

实现 StorageInterface，使用 SQLAlchemy ORM 操作 PostgreSQL 数据库。
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any, Tuple
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, and_, or_, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import sessionmaker, Session as DBSession

from .interface import StorageInterface
from .models import (
    Base, User, Session, Task, MonitoringResult, ProcessedItem,
    AiCriteria, PromptTemplate,
    UserApiConfig, UserNotificationConfig, UserPlatformAccount, AuditLog,
    UserGroup, UserGroupMember, GroupPermission
)
from .utils import (
    hash_password, verify_password, hash_token, generate_uuid,
    encrypt_sensitive, decrypt_sensitive
)
from src.config import PORTABLE_MODE, WEB_USERNAME, WEB_PASSWORD
from src.account_policy import validate_new_password, validate_username


class ApiConfigRevisionConflict(Exception):
    """Raised when a user's API config changed after the caller read it."""

    def __init__(self, current_revision: int):
        super().__init__("API configuration revision conflict")
        self.current_revision = int(current_revision)


class PostgresAdapter(StorageInterface):
    """
    PostgreSQL 存储适配器
    
    使用 SQLAlchemy ORM 实现完整的多用户数据隔离功能。
    """
    PERMISSION_CATEGORIES = ("tasks", "results", "accounts", "notify", "ai", "admin")
    SYSTEM_GROUP_DEFINITIONS = (
        {
            "code": "super_admin_group",
            "name": "超级管理员组",
            "description": "系统预置：全量权限",
            "is_system": True,
            "categories": {"tasks": True, "results": True, "accounts": True, "notify": True, "ai": True, "admin": True},
        },
        {
            "code": "admin_group",
            "name": "系统管理员组",
            "description": "系统预置：管理权限",
            "is_system": True,
            "categories": {"tasks": True, "results": True, "accounts": True, "notify": True, "ai": True, "admin": True},
        },
        {
            "code": "operator_group",
            "name": "操作员组",
            "description": "系统预置：日常运营权限",
            "is_system": True,
            "categories": {"tasks": True, "results": True, "accounts": True, "notify": True, "ai": False, "admin": False},
        },
        {
            "code": "viewer_group",
            "name": "查看者组",
            "description": "系统预置：只读权限",
            "is_system": True,
            "categories": {"tasks": False, "results": True, "accounts": False, "notify": False, "ai": False, "admin": False},
        },
    )
    ROLE_TO_SYSTEM_GROUP_CODE = {
        "super_admin": "super_admin_group",
        "admin": "admin_group",
        "operator": "operator_group",
        "viewer": "viewer_group",
    }
    def __init__(self, database_url: str, echo: bool = False):
        """
        初始化 PostgreSQL 适配器
        
        Args:
            database_url: 数据库连接URL，格式: postgresql://user:pass@host:port/dbname
            echo: 是否打印SQL语句（调试用）
        """
        self.engine = create_engine(
            database_url,
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            pool_recycle=1800,
            echo=echo
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.project_root = Path(__file__).resolve().parent.parent.parent
        self._processed_history_available: Optional[bool] = None

    def processed_history_available(self) -> bool:
        """检查独立去重历史是否存在；便携旧 schema 不擅自改表。"""
        if self._processed_history_available is None:
            with self.get_session() as session:
                self._processed_history_available = bool(session.execute(text(
                    "SELECT to_regclass('public.processed_items') IS NOT NULL"
                )).scalar_one())
        return self._processed_history_available
    
    def create_tables(self):
        """创建所有数据库表"""
        Base.metadata.create_all(bind=self.engine)
        with self.get_session() as session:
            # 保留已发行结果的去重历史；再次启动时只补入缺失键。
            session.execute(text("""
                INSERT INTO processed_items (id, owner_id, item_id, first_processed_at, last_processed_at)
                SELECT id, owner_id, item_id, COALESCE(crawled_at, now()), COALESCE(crawled_at, now())
                FROM monitoring_results
                WHERE owner_id IS NOT NULL AND item_id IS NOT NULL AND btrim(item_id) <> ''
                ON CONFLICT (owner_id, item_id) DO NOTHING
            """))
            self._ensure_system_groups(session)
            self._ensure_system_prompt_templates(session)
            self._ensure_system_ai_criteria(session)
            self._ensure_default_super_admin(session)
    
    def drop_tables(self):
        """删除所有数据库表（危险操作，仅用于测试）"""
        Base.metadata.drop_all(bind=self.engine)
    
    @contextmanager
    def get_session(self):
        """获取数据库会话的上下文管理器"""
        session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    
    def _to_dict(self, obj, exclude: List[str] = None) -> Dict[str, Any]:
        """将 ORM 对象转换为字典"""
        if obj is None:
            return None
        
        exclude = exclude or []
        result = {}
        
        for column in obj.__table__.columns:
            if column.name in exclude:
                continue
            value = getattr(obj, column.name)
            if isinstance(value, datetime):
                value = value.isoformat()
            elif hasattr(value, 'hex'):  # UUID
                value = str(value)
            result[column.name] = value
        
        return result

    def list_upstream_records(self, table: str, *, owner_id: str,
                              limit: int = 100) -> List[Dict[str, Any]]:
        """B2 新表的显式 owner 查询边界；业务路由须从认证会话传入 owner。"""
        order_columns = {
            "result_hidden_items": "item_id",
            "result_blacklist_rules": "id",
            "result_view_preferences": "page_key",
            "price_observations": "id",
            "criteria_generation_jobs": "id",
        }
        if table not in order_columns or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid upstream query scope")
        try:
            owner = str(UUID(owner_id))
        except (TypeError, ValueError, AttributeError):
            raise ValueError("upstream owner identity is invalid") from None
        from sqlalchemy import text
        with self.get_session() as session:
            version = session.execute(text("SELECT version FROM public.app_schema_version LIMIT 2")).fetchall()
            if version != [(2,)]:
                raise RuntimeError("upstream schema v2 is unavailable")
            rows = session.execute(text(
                f'SELECT * FROM public."{table}" WHERE owner_id = :owner '
                f'ORDER BY "{order_columns[table]}" LIMIT :limit'
            ), {"owner": owner, "limit": limit}).mappings().all()
            return [dict(row) for row in rows]

    def _split_task_payload(self, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """拆分任务数据，将未知字段收敛到 filters 中"""
        task_data = {key: value for key, value in task_data.items() if key != "stable_task_id"}
        allowed_keys = {column.name for column in Task.__table__.columns}
        base_data: Dict[str, Any] = {}
        extra_data: Dict[str, Any] = {}

        for key, value in task_data.items():
            if key in allowed_keys:
                base_data[key] = value
            else:
                extra_data[key] = value

        filters_value = base_data.get("filters")
        filters_data = filters_value if isinstance(filters_value, dict) else {}
        if extra_data:
            filters_data = {**filters_data, **extra_data}
            base_data["filters"] = filters_data

        return base_data

    def _merge_task_filters(self, task_dict: Dict[str, Any]) -> Dict[str, Any]:
        """将 filters 中的扩展字段合并回任务字典，保持旧字段兼容"""
        task_dict.pop("bayes_profile", None)
        task_dict.pop("cron", None)
        allowed_keys = {column.name for column in Task.__table__.columns}
        filters_value = task_dict.get("filters")
        if isinstance(filters_value, dict):
            for key, value in filters_value.items():
                if key not in allowed_keys and key not in task_dict:
                    task_dict[key] = value
        return task_dict

    def _build_group_payload(self, group: UserGroup, permissions: Optional[List[GroupPermission]] = None) -> Dict[str, Any]:
        """组装用户组返回结构，保持API返回稳定"""
        group_dict = self._to_dict(group)
        if permissions is None:
            permissions = list(group.permissions or [])
        group_dict["permissions"] = [
            {
                "category": item.category,
                "enabled": bool(item.enabled),
                "updated_at": item.updated_at.isoformat() if item.updated_at else None,
            }
            for item in permissions
        ]
        return group_dict

    def _ensure_group_permission_rows(self, session: DBSession, group_id: str):
        """确保用户组具备全量权限类别行"""
        existing = session.query(GroupPermission).filter(GroupPermission.group_id == group_id).all()
        existing_categories = {item.category for item in existing}
        for category in self.PERMISSION_CATEGORIES:
            if category in existing_categories:
                continue
            session.add(GroupPermission(group_id=group_id, category=category, enabled=False))

    def _ensure_system_groups(self, session: DBSession):
        """确保系统预置用户组与权限存在"""
        existing_groups = session.query(UserGroup).all()
        group_by_code = {group.code: group for group in existing_groups}
        for definition in self.SYSTEM_GROUP_DEFINITIONS:
            group = group_by_code.get(definition["code"])
            if not group:
                group = UserGroup(
                    code=definition["code"],
                    name=definition["name"],
                    description=definition["description"],
                    is_system=bool(definition["is_system"]),
                )
                session.add(group)
                session.flush()
            else:
                group.name = definition["name"]
                group.description = definition["description"]
                group.is_system = bool(definition["is_system"])
            self._ensure_group_permission_rows(session, str(group.id))
            permission_by_category = {
                item.category: item
                for item in session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
            }
            for category, enabled in definition["categories"].items():
                permission_row = permission_by_category.get(category)
                if permission_row:
                    permission_row.enabled = bool(enabled)

    def _sync_user_default_group(self, session: DBSession, user_id: str, role: str):
        """按角色将用户映射到默认系统组，避免新用户无组"""
        target_code = self.ROLE_TO_SYSTEM_GROUP_CODE.get((role or "viewer").lower(), "viewer_group")
        group = session.query(UserGroup).filter(UserGroup.code == target_code).first()
        if not group:
            return
        exists = session.query(UserGroupMember).filter(
            UserGroupMember.user_id == user_id,
            UserGroupMember.group_id == group.id
        ).first()
        if not exists:
            session.add(UserGroupMember(user_id=user_id, group_id=group.id))

    def _normalize_prompt_template_name(self, name: str) -> str:
        """标准化 Prompt 模板名称。"""
        normalized = str(name or "").strip()
        if not normalized:
            raise ValueError("Prompt 模板名称不能为空")
        if not normalized.lower().endswith(".txt"):
            normalized = f"{normalized}.txt"
        return normalized

    def _iter_system_prompt_templates(self) -> List[Dict[str, str]]:
        """扫描系统级 Prompt 模板（prompts/*.txt）。"""
        prompt_dir = self.project_root / "prompts"
        templates: List[Dict[str, str]] = []
        if not prompt_dir.exists():
            return templates

        for file_path in sorted(prompt_dir.glob("*.txt")):
            try:
                content = file_path.read_text(encoding="utf-8")
            except Exception:
                continue
            templates.append(
                {
                    "name": file_path.name,
                    "content": content,
                    "is_default": file_path.name == "base_prompt.txt",
                }
            )
        return templates

    def _ensure_system_prompt_templates(self, session: DBSession):
        """确保系统级 Prompt 模板存在。"""
        existing_templates = session.query(PromptTemplate).filter(PromptTemplate.owner_id == None).all()
        existing_names = {item.name for item in existing_templates if item.name}

        for template in self._iter_system_prompt_templates():
            template_name = self._normalize_prompt_template_name(template.get("name"))
            if template_name in existing_names:
                continue
            session.add(
                PromptTemplate(
                    owner_id=None,
                    name=template_name,
                    content=str(template.get("content") or ""),
                    is_default=bool(template.get("is_default")),
                )
            )
            existing_names.add(template_name)


    def _ensure_default_super_admin(self, session: DBSession):
        """确保默认登录账户在数据库中具备超级管理员能力。"""
        if PORTABLE_MODE:
            # Portable first-admin bootstrap is a separate, authenticated flow.
            # Never create, elevate, or reactivate an account as a schema side
            # effect in the normal portable application path.
            return

        default_username = (WEB_USERNAME() or "admin").strip() or "admin"
        default_password = WEB_PASSWORD() or "admin123"

        existing_default_user = session.query(User).filter(User.username == default_username).first()
        if existing_default_user:
            if (existing_default_user.role or "").lower() != "super_admin":
                existing_default_user.role = "super_admin"
            if not bool(existing_default_user.is_active):
                existing_default_user.is_active = True
            self._sync_user_default_group(session, str(existing_default_user.id), "super_admin")
            return

        has_any_user = session.query(User.id).first()
        if has_any_user:
            return

        created_user = User(
            username=default_username,
            password_hash=hash_password(default_password),
            role="super_admin",
            is_active=True,
        )
        session.add(created_user)
        session.flush()
        self._sync_user_default_group(session, str(created_user.id), "super_admin")
        self._bootstrap_user_base_assets(session, str(created_user.id))

    def _iter_system_ai_criteria_templates(self) -> List[Dict[str, str]]:
        """扫描系统级 AI 标准模板（requirement/ 与 criteria/）。"""
        template_sources = (
            ("requirement", self.project_root / "requirement"),
            ("criteria", self.project_root / "criteria"),
        )
        templates: List[Dict[str, str]] = []

        for source, directory in template_sources:
            if not directory.exists():
                continue
            for file_path in sorted(directory.glob("*.txt")):
                try:
                    content = file_path.read_text(encoding="utf-8").strip()
                except Exception:
                    continue
                if not content:
                    continue
                templates.append(
                    {
                        "source": source,
                        "name": file_path.stem,
                        "content": content,
                    }
                )

        return templates

    def _ensure_system_ai_criteria(self, session: DBSession):
        """确保系统级 AI 标准存在，为新用户初始化提供基线资源。"""
        existing_system = session.query(AiCriteria).filter(AiCriteria.owner_id == None).all()
        existing_by_name = {item.name: item for item in existing_system}

        for template in self._iter_system_ai_criteria_templates():
            template_name = (template.get("name") or "").strip()
            if not template_name or template_name in existing_by_name:
                continue
            new_criteria = AiCriteria(
                owner_id=None,
                name=template_name,
                content=template.get("content") or "",
                is_default=True,
            )
            session.add(new_criteria)
            session.flush()
            existing_by_name[template_name] = new_criteria

    def _bootstrap_user_base_assets(self, session: DBSession, user_id: str):
        """为新用户补齐系统级基础资源，保证开箱可用。"""
        self._ensure_system_ai_criteria(session)

        system_criteria = session.query(AiCriteria).filter(AiCriteria.owner_id == None).all()
        user_criteria_names = {
            item.name
            for item in session.query(AiCriteria).filter(AiCriteria.owner_id == user_id).all()
            if item.name
        }
        for system_item in system_criteria:
            if system_item.name in user_criteria_names:
                continue
            copied_criteria = AiCriteria(
                owner_id=user_id,
                name=system_item.name,
                content=system_item.content,
                is_default=bool(system_item.is_default),
            )
            session.add(copied_criteria)

    
    # ============== 用户管理 ==============
    
    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        """根据ID获取用户"""
        with self.get_session() as session:
            user = session.query(User).filter(User.id == user_id).first()
            return self._to_dict(user, exclude=['password_hash'])
    
    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        """根据用户名获取用户"""
        with self.get_session() as session:
            user = session.query(User).filter(User.username == username).first()
            if user:
                result = self._to_dict(user)
                result['password_hash'] = user.password_hash  # 保留用于验证
                return result
            return None
    
    def create_user(self, user_data: Dict[str, Any]) -> Dict[str, Any]:
        """创建新用户"""
        user_data = dict(user_data)
        validate_username(user_data.get('username'))
        if 'password' in user_data:
            validate_new_password(user_data['password'])
        with self.get_session() as session:
            self._ensure_system_groups(session)
            # 密码加密
            if 'password' in user_data:
                user_data['password_hash'] = hash_password(user_data.pop('password'))
            
            user = User(**user_data)
            session.add(user)
            session.flush()
            self._sync_user_default_group(session, str(user.id), user.role)
            self._bootstrap_user_base_assets(session, str(user.id))
            return self._to_dict(user, exclude=['password_hash'])
    
    def update_user(self, user_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """更新用户信息"""
        updates = dict(updates)
        if 'username' in updates:
            validate_username(updates['username'])
        if 'password' in updates:
            validate_new_password(updates['password'])
        with self.get_session() as session:
            user = session.query(User).filter(User.id == user_id).first()
            if not user:
                return None
            
            # 密码加密
            if 'password' in updates:
                updates['password_hash'] = hash_password(updates.pop('password'))
            if PORTABLE_MODE and ('password_hash' in updates or updates.get('is_active') is False):
                # Commit password/deactivation and revocation atomically.
                session.query(Session).filter(Session.user_id == user_id).delete()
            
            for key, value in updates.items():
                if hasattr(user, key):
                    setattr(user, key, value)
            
            session.flush()
            return self._to_dict(user, exclude=['password_hash'])
    
    def list_users(self, skip: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
        """获取用户列表"""
        with self.get_session() as session:
            users = session.query(User).offset(skip).limit(limit).all()
            return [self._to_dict(u, exclude=['password_hash']) for u in users]
    
    def delete_user(self, user_id: str) -> bool:
        """删除用户"""
        with self.get_session() as session:
            user = session.query(User).filter(User.id == user_id).first()
            if user:
                session.delete(user)
                return True
            return False

    # ============== 用户组管理 ==============

    def create_user_group(self, group_data: Dict[str, Any]) -> Dict[str, Any]:
        """创建用户组"""
        with self.get_session() as session:
            self._ensure_system_groups(session)
            code = (group_data.get("code") or "").strip().lower()
            name = (group_data.get("name") or "").strip()
            if not code or not name:
                raise ValueError("用户组 code 和 name 不能为空")

            exists = session.query(UserGroup).filter(UserGroup.code == code).first()
            if exists:
                raise ValueError(f"用户组标识 {code} 已存在")

            group = UserGroup(
                code=code,
                name=name,
                description=group_data.get("description"),
                is_system=bool(group_data.get("is_system", False)),
                created_by=group_data.get("created_by"),
            )
            session.add(group)
            session.flush()
            self._ensure_group_permission_rows(session, str(group.id))
            permission_data = group_data.get("permissions")
            if isinstance(permission_data, dict):
                permission_rows = session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
                permission_map = {item.category: item for item in permission_rows}
                for category in self.PERMISSION_CATEGORIES:
                    if category not in permission_data:
                        continue
                    row = permission_map.get(category)
                    if row:
                        row.enabled = bool(permission_data.get(category))
            permissions = session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
            return self._build_group_payload(group, permissions)

    def get_user_group(self, group_id: str) -> Optional[Dict[str, Any]]:
        """根据ID获取用户组"""
        with self.get_session() as session:
            group = session.query(UserGroup).filter(UserGroup.id == group_id).first()
            if not group:
                return None
            self._ensure_group_permission_rows(session, str(group.id))
            permissions = session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
            return self._build_group_payload(group, permissions)

    def list_user_groups(self) -> List[Dict[str, Any]]:
        """获取用户组列表"""
        with self.get_session() as session:
            self._ensure_system_groups(session)
            groups = session.query(UserGroup).order_by(UserGroup.is_system.desc(), UserGroup.created_at.asc()).all()
            all_permissions = session.query(GroupPermission).all()
            permission_map: Dict[str, List[GroupPermission]] = {}
            for permission in all_permissions:
                key = str(permission.group_id)
                permission_map.setdefault(key, []).append(permission)
            result = []
            for group in groups:
                group_key = str(group.id)
                payload = self._build_group_payload(group, permission_map.get(group_key, []))
                member_count = session.query(UserGroupMember).filter(UserGroupMember.group_id == group.id).count()
                payload["member_count"] = member_count
                result.append(payload)
            return result

    def update_user_group(self, group_id: str, group_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """更新用户组"""
        with self.get_session() as session:
            group = session.query(UserGroup).filter(UserGroup.id == group_id).first()
            if not group:
                return None

            if "code" in group_data:
                new_code = (group_data.get("code") or "").strip().lower()
                if not new_code:
                    raise ValueError("用户组 code 不能为空")
                exists = session.query(UserGroup).filter(
                    UserGroup.code == new_code,
                    UserGroup.id != group.id
                ).first()
                if exists:
                    raise ValueError(f"用户组标识 {new_code} 已存在")
                group.code = new_code

            if "name" in group_data:
                new_name = (group_data.get("name") or "").strip()
                if not new_name:
                    raise ValueError("用户组名称不能为空")
                group.name = new_name

            if "description" in group_data:
                group.description = group_data.get("description")

            if "permissions" in group_data and isinstance(group_data["permissions"], dict):
                self._ensure_group_permission_rows(session, str(group.id))
                permission_rows = session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
                permission_map = {item.category: item for item in permission_rows}
                for category, enabled in group_data["permissions"].items():
                    if category not in self.PERMISSION_CATEGORIES:
                        continue
                    row = permission_map.get(category)
                    if row:
                        row.enabled = bool(enabled)

            session.flush()
            permissions = session.query(GroupPermission).filter(GroupPermission.group_id == group.id).all()
            return self._build_group_payload(group, permissions)

    def delete_user_group(self, group_id: str) -> bool:
        """删除用户组"""
        with self.get_session() as session:
            group = session.query(UserGroup).filter(UserGroup.id == group_id).first()
            if not group:
                return False
            if group.is_system:
                raise ValueError("系统预置组不可删除")
            session.delete(group)
            return True

    def get_user_groups(self, user_id: str) -> List[Dict[str, Any]]:
        """获取用户所属用户组"""
        with self.get_session() as session:
            self._ensure_system_groups(session)
            rows = session.query(UserGroupMember).filter(UserGroupMember.user_id == user_id).all()
            if not rows:
                # 兼容历史数据：首次读取时为老用户补齐默认系统组，便于切换到用户组单体系
                user = session.query(User).filter(User.id == user_id).first()
                if user:
                    self._sync_user_default_group(session, str(user.id), user.role)
                    session.flush()
                    rows = session.query(UserGroupMember).filter(UserGroupMember.user_id == user_id).all()
            group_ids = [row.group_id for row in rows]
            if not group_ids:
                return []
            groups = session.query(UserGroup).filter(UserGroup.id.in_(group_ids)).all()
            permissions = session.query(GroupPermission).filter(GroupPermission.group_id.in_(group_ids)).all()
            permission_map: Dict[str, List[GroupPermission]] = {}
            for permission in permissions:
                permission_map.setdefault(str(permission.group_id), []).append(permission)
            return [
                self._build_group_payload(group, permission_map.get(str(group.id), []))
                for group in groups
            ]

    def set_user_groups(self, user_id: str, group_ids: List[str]) -> bool:
        """覆盖设置用户所属组"""
        with self.get_session() as session:
            self._ensure_system_groups(session)
            user = session.query(User).filter(User.id == user_id).first()
            if not user:
                return False

            normalized_group_ids = [group_id for group_id in group_ids if group_id]
            if normalized_group_ids:
                existing_groups = session.query(UserGroup.id).filter(UserGroup.id.in_(normalized_group_ids)).all()
                existing_group_id_set = {str(item[0]) for item in existing_groups}
                unknown_group_ids = [group_id for group_id in normalized_group_ids if group_id not in existing_group_id_set]
                if unknown_group_ids:
                    raise ValueError(f"用户组不存在: {unknown_group_ids}")

            session.query(UserGroupMember).filter(UserGroupMember.user_id == user_id).delete()
            for group_id in normalized_group_ids:
                session.add(UserGroupMember(user_id=user_id, group_id=group_id))
            return True

    def get_group_permissions(self, group_id: str) -> List[Dict[str, Any]]:
        """获取用户组权限"""
        with self.get_session() as session:
            group = session.query(UserGroup).filter(UserGroup.id == group_id).first()
            if not group:
                return []
            self._ensure_group_permission_rows(session, group_id)
            permissions = session.query(GroupPermission).filter(GroupPermission.group_id == group_id).all()
            return [
                {
                    "category": row.category,
                    "enabled": bool(row.enabled),
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }
                for row in permissions
            ]

    def set_group_permissions(self, group_id: str, categories: Dict[str, bool]) -> bool:
        """设置用户组权限"""
        with self.get_session() as session:
            group = session.query(UserGroup).filter(UserGroup.id == group_id).first()
            if not group:
                return False
            self._ensure_group_permission_rows(session, group_id)
            permission_rows = session.query(GroupPermission).filter(GroupPermission.group_id == group_id).all()
            permission_map = {item.category: item for item in permission_rows}
            for category in self.PERMISSION_CATEGORIES:
                if category not in categories:
                    continue
                row = permission_map.get(category)
                if row:
                    row.enabled = bool(categories.get(category))
            return True
    
    # ============== 会话管理 ==============
    
    def create_session(self, session_data: Dict[str, Any]) -> Dict[str, Any]:
        """创建会话"""
        with self.get_session() as db_session:
            # 对 token 进行哈希
            if 'token' in session_data:
                session_data['token_hash'] = hash_token(session_data.pop('token'))
            
            session = Session(**session_data)
            db_session.add(session)
            db_session.flush()
            return self._to_dict(session)
    
    def get_session_by_token(self, token_hash: str) -> Optional[Dict[str, Any]]:
        """根据token哈希获取会话"""
        with self.get_session() as db_session:
            session = db_session.query(Session).filter(
                Session.token_hash == token_hash,
                Session.expires_at > (datetime.now(timezone.utc) if PORTABLE_MODE else datetime.utcnow())
            ).first()
            return self._to_dict(session)
    
    def delete_session(self, session_id: str) -> bool:
        """删除会话"""
        with self.get_session() as db_session:
            session = db_session.query(Session).filter(Session.id == session_id).first()
            if session:
                db_session.delete(session)
                return True
            return False
    
    def delete_user_sessions(self, user_id: str) -> int:
        """删除用户的所有会话"""
        with self.get_session() as db_session:
            count = db_session.query(Session).filter(Session.user_id == user_id).delete()
            return count
    
    # ============== 任务管理 ==============
    
    def get_tasks(self, owner_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """获取任务列表"""
        with self.get_session() as session:
            query = session.query(Task)
            if owner_id:
                query = query.filter(Task.owner_id == owner_id)
            tasks = query.order_by(Task.order).all()
            return [self._merge_task_filters(self._to_dict(t)) for t in tasks]
    
    def get_task_by_name(self, task_name: str, owner_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """根据任务名获取任务"""
        with self.get_session() as session:
            query = session.query(Task).filter(Task.task_name == task_name)
            if owner_id:
                query = query.filter(Task.owner_id == owner_id)
            task = query.first()
            return self._merge_task_filters(self._to_dict(task))
    
    def save_task(self, task_data: Dict[str, Any], owner_id: Optional[str] = None) -> Dict[str, Any]:
        """保存任务"""
        with self.get_session() as session:
            task_data = self._split_task_payload(task_data)
            task_name = task_data.get('task_name')
            
            # 设置所有者
            if owner_id:
                task_data['owner_id'] = owner_id
            
            # 查找是否存在
            existing = session.query(Task).filter(
                Task.task_name == task_name,
                Task.owner_id == task_data.get('owner_id')
            ).with_for_update().first()
            
            if existing:
                if "filters" in task_data:
                    existing_filters = existing.filters if isinstance(existing.filters, dict) else {}
                    incoming_filters = task_data.get("filters")
                    if isinstance(incoming_filters, dict):
                        task_data["filters"] = {**existing_filters, **incoming_filters}
                for key, value in task_data.items():
                    if hasattr(existing, key) and key != 'id':
                        setattr(existing, key, value)
                session.flush()
                return self._merge_task_filters(self._to_dict(existing))
            else:
                # 设置order
                if 'order' not in task_data:
                    max_order = session.query(Task.order).filter(
                        Task.owner_id == task_data.get('owner_id')
                    ).order_by(Task.order.desc()).first()
                    task_data['order'] = (max_order[0] if max_order else 0) + 1
                
                task = Task(**task_data)
                session.add(task)
                session.flush()
                return self._merge_task_filters(self._to_dict(task))
    
    def delete_task(self, task_name: str, owner_id: Optional[str] = None) -> bool:
        """删除任务"""
        with self.get_session() as session:
            query = session.query(Task).filter(Task.task_name == task_name)
            if owner_id:
                query = query.filter(Task.owner_id == owner_id)
            count = query.delete()
            return count > 0
    
    def update_task_order(self, ordered_names: List[str], owner_id: Optional[str] = None) -> bool:
        """更新任务排序"""
        with self.get_session() as session:
            for i, name in enumerate(ordered_names):
                query = session.query(Task).filter(Task.task_name == name)
                if owner_id:
                    query = query.filter(Task.owner_id == owner_id)
                task = query.first()
                if task:
                    task.order = i + 1
            return True
    
    # ============== 监控结果管理 ==============

    def _get_task_by_name(self, session: DBSession, task_name: str, owner_id: Optional[str]) -> Optional[Task]:
        """按任务名获取任务对象。"""
        task_query = session.query(Task).filter(Task.task_name == task_name)
        if owner_id:
            task_query = task_query.filter(Task.owner_id == owner_id)
        return task_query.first()

    def _extract_result_item_id(self, result_data: Dict[str, Any]) -> str:
        """提取并规范化结果去重键，缺失商品ID时回退链接哈希。"""
        product_info = result_data.get("商品信息") if isinstance(result_data, dict) else {}
        if not isinstance(product_info, dict):
            product_info = {}

        raw_item_id = product_info.get("商品ID")
        item_id = str(raw_item_id).strip() if raw_item_id is not None else ""
        if item_id:
            return item_id

        raw_link = product_info.get("商品链接")
        link = str(raw_link).strip() if raw_link is not None else ""
        if not link:
            return ""
        link_key = link.split('&', 1)[0]
        if not link_key:
            return ""
        return f"link:{hashlib.sha1(link_key.encode('utf-8')).hexdigest()}"

    def _build_result_payload(
        self,
        session: DBSession,
        task_name: str,
        result_data: Dict[str, Any],
        owner_id: Optional[str],
    ) -> Dict[str, Any]:
        """构造监控结果入库载荷。"""
        task = self._get_task_by_name(session, task_name, owner_id)
        task_id = task.id if task else None
        item_id = self._extract_result_item_id(result_data)

        ai_analysis = result_data.get("ai_analysis") or result_data.get("AI分析") or {}
        if not isinstance(ai_analysis, dict):
            ai_analysis = {}

        recommended_levels = {"STRONG_BUY", "CAUTIOUS_BUY", "CONDITIONAL_BUY"}
        recommendation_level = str(ai_analysis.get("recommendation_level") or "").strip()
        if ai_analysis:
            from src.visual_filters import is_analysis_recommended
            is_recommended = is_analysis_recommended(ai_analysis)
        elif isinstance(result_data.get("is_recommended"), bool):
            is_recommended = bool(result_data.get("is_recommended"))
        elif recommendation_level:
            is_recommended = recommendation_level in recommended_levels
        else:
            is_recommended = bool(ai_analysis.get("is_recommended", False))

        recommendation_score = result_data.get("推荐度")
        product_info = result_data.get("商品信息")
        if not isinstance(product_info, dict):
            product_info = {}
        else:
            product_info = dict(product_info)
        if item_id and not str(product_info.get("商品ID") or "").strip():
            product_info["商品ID"] = item_id
        from src.dify_mardi.stream_state import stamp
        product_info = stamp(product_info, owner_id, task_id, result_data.get("_workflow_ready", False))

        seller_info = result_data.get("卖家信息")
        if not isinstance(seller_info, dict):
            seller_info = {}

        return {
            "owner_id": owner_id or None,
            "task_id": task_id,
            "item_id": item_id,
            "product_info": product_info,
            "seller_info": seller_info,
            "ai_analysis": ai_analysis,
            "ml_precalc": result_data.get("ml_precalc"),
            "recommendation_score": recommendation_score,
            "is_recommended": is_recommended,
        }
    
    def save_result(self, task_name: str, result_data: Dict[str, Any], owner_id: Optional[str] = None) -> Dict[str, Any]:
        """保存监控结果"""
        if owner_id and not self.processed_history_available():
            raise RuntimeError("数据库尚未具备独立去重历史，拒绝写入商品结果")
        with self.get_session() as session:
            payload = self._build_result_payload(session, task_name, result_data, owner_id)
            if not payload.get("item_id"):
                legacy_payload = json.dumps(result_data or {}, ensure_ascii=False, sort_keys=True)
                payload["item_id"] = f"legacy:{hashlib.sha1(legacy_payload.encode('utf-8')).hexdigest()}"
                if isinstance(payload.get("product_info"), dict):
                    payload["product_info"]["商品ID"] = payload["item_id"]

            result = MonitoringResult(**payload)
            
            session.add(result)
            session.flush()
            if owner_id:
                session.execute(
                    insert(ProcessedItem)
                    .values(id=result.id, owner_id=owner_id, item_id=payload["item_id"])
                    .on_conflict_do_nothing(index_elements=["owner_id", "item_id"])
                )
            return self._to_dict(result)

    def update_result_if_exists(
        self, task_name: str, result_data: Dict[str, Any], owner_id: Optional[str] = None
    ) -> bool:
        """将本次图片预筛检查点替换为完整商品结果。"""
        if owner_id and not self.processed_history_available():
            raise RuntimeError("数据库尚未具备独立去重历史，拒绝更新商品结果")
        with self.get_session() as session:
            payload = self._build_result_payload(session, task_name, result_data, owner_id)
            item_id = payload.get("item_id")
            if not item_id:
                return False
            query = session.query(MonitoringResult).filter(MonitoringResult.item_id == item_id)
            query = query.filter(MonitoringResult.owner_id == owner_id) if owner_id else query.filter(MonitoringResult.owner_id.is_(None))
            result = query.with_for_update().first()
            if result is None:
                return False
            # 人工复核随结果保留；图文或规格变化由清洗指纹判定是否需重审。
            for review_key in ("_result_cleaning_review", "_duplicate_review"):
                saved_review = (result.product_info or {}).get(review_key)
                if saved_review is not None:
                    payload["product_info"][review_key] = saved_review
            from src.dify_mardi.stream_state import preserve
            preserve(result.product_info or {}, payload["product_info"])
            for key in ("product_info", "seller_info", "ai_analysis", "ml_precalc", "recommendation_score", "is_recommended"):
                setattr(result, key, payload[key])
            session.flush()
            return True
    
    def get_results(
        self, 
        task_name: str, 
        owner_id: Optional[str] = None,
        limit: int = 100, 
        offset: int = 0,
        recommended_only: bool = False,
        keyword: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """获取监控结果列表"""
        with self.get_session() as session:
            # 获取任务ID
            task_query = session.query(Task).filter(Task.task_name == task_name)
            if owner_id:
                task_query = task_query.filter(Task.owner_id == owner_id)
            task = task_query.first()
            if not task:
                return []
            
            query = session.query(MonitoringResult).filter(MonitoringResult.task_id == task.id)
            
            if owner_id:
                query = query.filter(MonitoringResult.owner_id == owner_id)
            
            if recommended_only:
                query = query.filter(MonitoringResult.is_recommended == True)
            
            # 关键词筛选 (JSONB查询)
            if keyword:
                query = query.filter(
                    MonitoringResult.product_info['商品标题'].astext.ilike(f'%{keyword}%')
                )
            
            results = query.order_by(MonitoringResult.crawled_at.desc()).offset(offset).limit(limit).all()
            return [self._result_to_legacy_format(r) for r in results]
    
    def _result_to_legacy_format(self, result: MonitoringResult) -> Dict[str, Any]:
        """将结果转换为旧格式（保持兼容性）"""
        return {
            "_dewu_source": str(result.id),
            "商品信息": result.product_info or {},
            "卖家信息": result.seller_info or {},
            "AI分析": result.ai_analysis or {},
            "ml_precalc": result.ml_precalc or {},
            "推荐度": result.recommendation_score,
            "is_recommended": result.is_recommended,
            "crawled_at": result.crawled_at.isoformat() if result.crawled_at else None
        }
    
    def get_result_by_item_id(self, item_id: str, owner_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """根据商品ID获取结果"""
        with self.get_session() as session:
            query = session.query(MonitoringResult).filter(MonitoringResult.item_id == item_id)
            if owner_id:
                query = query.filter(MonitoringResult.owner_id == owner_id)
            result = query.first()
            return self._result_to_legacy_format(result) if result else None

    def result_exists(
        self,
        item_id: str,
        owner_id: Optional[str] = None,
        task_name: Optional[str] = None
    ) -> bool:
        """检查结果是否已存在。"""
        normalized_item_id = str(item_id or "").strip()
        if not normalized_item_id:
            return False
        if owner_id and not self.processed_history_available():
            raise RuntimeError("数据库尚未具备独立去重历史，拒绝判定商品为新商品")

        with self.get_session() as session:
            if owner_id:
                history = session.query(ProcessedItem).filter(
                    ProcessedItem.owner_id == owner_id,
                    ProcessedItem.item_id == normalized_item_id,
                ).first()
                if history is not None:
                    return history.reprocess_requested_at is None

            query = session.query(MonitoringResult).filter(MonitoringResult.item_id == normalized_item_id)
            if owner_id:
                query = query.filter(MonitoringResult.owner_id == owner_id)
            else:
                query = query.filter(MonitoringResult.owner_id.is_(None))

            # 当前数据库唯一约束为(owner_id, item_id)，为保持软硬去重口径一致，
            # PostgreSQL 后端在未完成task维度迁移前始终按owner范围判重。

            return query.first() is not None

    def save_result_if_absent(
        self,
        task_name: str,
        result_data: Dict[str, Any],
        owner_id: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """结果和持久去重历史在同一事务内保存。"""
        if owner_id and not self.processed_history_available():
            raise RuntimeError("数据库尚未具备独立去重历史，拒绝写入商品结果")
        with self.get_session() as session:
            payload = self._build_result_payload(session, task_name, result_data, owner_id)
            item_id = payload.get("item_id")
            if not item_id:
                return None, False

            reprocessed = False
            history_created = False
            if owner_id:
                history_insert = (
                    insert(ProcessedItem)
                    .values(owner_id=owner_id, item_id=item_id)
                    .on_conflict_do_nothing(index_elements=["owner_id", "item_id"])
                    .returning(ProcessedItem.id)
                )
                history_created = session.execute(history_insert).scalar_one_or_none() is not None
                if not history_created:
                    history = session.query(ProcessedItem).filter(
                        ProcessedItem.owner_id == owner_id,
                        ProcessedItem.item_id == item_id,
                    ).with_for_update().one()
                    if history.reprocess_requested_at is None:
                        return None, False
                    reprocessed = True
                    history.reprocess_requested_at = None
                    history.last_processed_at = func.now()

            if reprocessed:
                existing = session.query(MonitoringResult).filter(
                    MonitoringResult.owner_id == owner_id,
                    MonitoringResult.item_id == item_id,
                ).with_for_update().first()
                if existing is not None:
                    for key, value in payload.items():
                        if key not in {"owner_id", "item_id"}:
                            setattr(existing, key, value)
                    existing.crawled_at = func.now()
                    session.add(AuditLog(
                        user_id=owner_id, action="dedup_reprocessed", resource_type="processed_items",
                        resource_id=item_id, details={"task_name": task_name},
                    ))
                    session.flush()
                    refreshed = self._result_to_legacy_format(existing)
                    refreshed["_dedup_reprocessed"] = True
                    return refreshed, True

            insert_stmt = (
                insert(MonitoringResult)
                .values(**payload)
                .on_conflict_do_nothing(index_elements=["owner_id", "item_id"])
                .returning(MonitoringResult.id)
            )
            inserted_id = session.execute(insert_stmt).scalar_one_or_none()
            if inserted_id is None:
                if history_created:
                    session.add(AuditLog(
                        user_id=owner_id, action="dedup_recorded", resource_type="processed_items",
                        resource_id=item_id, details={"task_name": task_name, "source": "existing_result"},
                    ))
                return None, False

            created = session.query(MonitoringResult).filter(MonitoringResult.id == inserted_id).first()
            if not created:
                return None, False
            if owner_id:
                session.add(AuditLog(
                    user_id=owner_id,
                    action="dedup_reprocessed" if reprocessed else "dedup_recorded",
                    resource_type="processed_items", resource_id=item_id,
                    details={"task_name": task_name},
                ))
            saved = self._result_to_legacy_format(created)
            if reprocessed:
                saved["_dedup_reprocessed"] = True
            return saved, True

    def request_result_reprocess(self, owner_id: str, item_ids: Optional[List[str]] = None) -> int:
        """显式允许重新分析选中商品，或重置该用户的全部去重历史。"""
        if not self.processed_history_available():
            raise RuntimeError("当前便携数据库版本尚不支持独立去重历史")
        normalized_ids = sorted({str(item_id).strip() for item_id in (item_ids or []) if str(item_id).strip()})
        with self.get_session() as session:
            query = session.query(ProcessedItem).filter(ProcessedItem.owner_id == owner_id)
            if item_ids is not None:
                query = query.filter(ProcessedItem.item_id.in_(normalized_ids))
            count = query.update({ProcessedItem.reprocess_requested_at: func.now()}, synchronize_session=False)
            if count:
                session.add(AuditLog(
                    user_id=owner_id,
                    action="dedup_reprocess_requested",
                    resource_type="processed_items",
                    details={"count": count, "scope": "selected" if item_ids is not None else "all",
                             "item_ids": normalized_ids if item_ids is not None else None},
                ))
            return count
    
    def delete_results(
        self, 
        task_name: str, 
        owner_id: Optional[str] = None,
        item_ids: Optional[List[str]] = None
    ) -> int:
        """删除监控结果"""
        with self.get_session() as session:
            # 获取任务ID
            task_query = session.query(Task).filter(Task.task_name == task_name)
            if owner_id:
                task_query = task_query.filter(Task.owner_id == owner_id)
            task = task_query.first()
            if not task:
                return 0
            
            query = session.query(MonitoringResult).filter(MonitoringResult.task_id == task.id)
            
            if owner_id:
                query = query.filter(MonitoringResult.owner_id == owner_id)
            
            if item_ids:
                query = query.filter(MonitoringResult.item_id.in_(item_ids))
            
            count = query.delete(synchronize_session=False)
            if count and owner_id:
                session.add(AuditLog(
                    user_id=owner_id,
                    action="results_deleted",
                    resource_type="monitoring_results",
                    resource_id=str(task.id),
                    details={"count": count, "item_ids": item_ids if item_ids else None},
                ))
            return count


    # ============== Prompt 模板管理 ==============

    def list_prompt_templates(
        self,
        owner_id: Optional[str] = None,
        include_system: bool = True
    ) -> List[Dict[str, Any]]:
        """获取 Prompt 模板列表（用户模板优先，可包含系统模板）。"""
        with self.get_session() as session:
            records: List[PromptTemplate] = []
            if owner_id:
                records.extend(
                    session.query(PromptTemplate)
                    .filter(PromptTemplate.owner_id == owner_id)
                    .order_by(PromptTemplate.name.asc())
                    .all()
                )
            if include_system:
                records.extend(
                    session.query(PromptTemplate)
                    .filter(PromptTemplate.owner_id == None)
                    .order_by(PromptTemplate.name.asc())
                    .all()
                )

            dedup_by_name: Dict[str, Dict[str, Any]] = {}
            for record in records:
                normalized = self._to_dict(record)
                name = str(normalized.get("name") or "")
                if not name:
                    continue
                if name not in dedup_by_name:
                    dedup_by_name[name] = normalized
            return list(dedup_by_name.values())

    def get_prompt_template(self, name: str, owner_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """获取 Prompt 模板（用户优先，系统回退）。"""
        normalized_name = self._normalize_prompt_template_name(name)
        with self.get_session() as session:
            if owner_id:
                user_template = session.query(PromptTemplate).filter(
                    PromptTemplate.owner_id == owner_id,
                    PromptTemplate.name == normalized_name
                ).first()
                if user_template:
                    return self._to_dict(user_template)

            system_template = session.query(PromptTemplate).filter(
                PromptTemplate.owner_id == None,
                PromptTemplate.name == normalized_name
            ).first()
            return self._to_dict(system_template)

    def save_prompt_template(self, template: Dict[str, Any], owner_id: Optional[str] = None) -> Dict[str, Any]:
        """保存 Prompt 模板。"""
        normalized_name = self._normalize_prompt_template_name(
            template.get("name") or template.get("filename") or template.get("id")
        )
        normalized_owner = str(owner_id).strip() if owner_id else None
        content = str(template.get("content") or "")
        is_default = bool(template.get("is_default", normalized_name == "base_prompt.txt"))

        with self.get_session() as session:
            existing = session.query(PromptTemplate).filter(
                PromptTemplate.owner_id == normalized_owner,
                PromptTemplate.name == normalized_name
            ).first()
            if existing:
                existing.content = content
                existing.is_default = is_default
                session.flush()
                return self._to_dict(existing)

            created = PromptTemplate(
                owner_id=normalized_owner,
                name=normalized_name,
                content=content,
                is_default=is_default,
            )
            session.add(created)
            session.flush()
            return self._to_dict(created)

    # ============== AI标准管理 ==============
    
    def get_ai_criteria(self, criteria_id: str) -> Optional[Dict[str, Any]]:
        """获取AI标准"""
        with self.get_session() as session:
            criteria = session.query(AiCriteria).filter(AiCriteria.id == criteria_id).first()
            return self._to_dict(criteria)
    
    def list_ai_criteria(self, owner_id: Optional[str] = None, include_system: bool = True) -> List[Dict[str, Any]]:
        """获取AI标准列表"""
        with self.get_session() as session:
            conditions = []
            
            if owner_id:
                conditions.append(AiCriteria.owner_id == owner_id)
            if include_system:
                conditions.append(AiCriteria.owner_id == None)
            
            if conditions:
                query = session.query(AiCriteria).filter(or_(*conditions))
            else:
                query = session.query(AiCriteria)
            
            criteria_list = query.all()
            return [self._to_dict(c) for c in criteria_list]
    
    def save_ai_criteria(self, criteria_data: Dict[str, Any], owner_id: Optional[str] = None) -> Dict[str, Any]:
        """保存AI标准"""
        with self.get_session() as session:
            if owner_id:
                criteria_data['owner_id'] = owner_id
            
            criteria_id = criteria_data.get('id')
            if criteria_id:
                existing = session.query(AiCriteria).filter(AiCriteria.id == criteria_id).first()
                if existing:
                    for key, value in criteria_data.items():
                        if hasattr(existing, key) and key != 'id':
                            setattr(existing, key, value)
                    session.flush()
                    config_dict = self._to_dict(existing)
                    if config_dict.get('config_encrypted'):
                        import json
                        config_dict['config'] = json.loads(
                            decrypt_sensitive(str(user_id), config_dict['config_encrypted'])
                        )
                        del config_dict['config_encrypted']
                    return config_dict
            
            criteria = AiCriteria(**{k: v for k, v in criteria_data.items() if k != 'id'})
            session.add(criteria)
            session.flush()
            return self._to_dict(criteria)
    
    def delete_ai_criteria(self, criteria_id: str, owner_id: Optional[str] = None) -> bool:
        """删除AI标准"""
        with self.get_session() as session:
            query = session.query(AiCriteria).filter(AiCriteria.id == criteria_id)
            if owner_id:
                query = query.filter(AiCriteria.owner_id == owner_id)
            count = query.delete()
            return count > 0
    
    # ============== 用户API配置管理 ==============

    _API_CONFIG_REVISION_KEY = "__config_revision"

    @staticmethod
    def _lock_user_api_config_writes(session: DBSession, user_id: str) -> None:
        """Serialize API-config changes per user, including first-row creation."""
        from sqlalchemy import text
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:user_id, 0))"),
            {"user_id": str(user_id)},
        )

    @classmethod
    def _api_config_revision(cls, config: Optional[UserApiConfig]) -> int:
        extra_config = config.extra_config if config and isinstance(config.extra_config, dict) else {}
        if cls._API_CONFIG_REVISION_KEY not in extra_config:
            # Legacy rows predate revisions; reserve zero for a user with no row.
            return 1 if config is not None else 0
        try:
            return max(0, int(extra_config.get(cls._API_CONFIG_REVISION_KEY, 0)))
        except (TypeError, ValueError):
            return 1 if config is not None else 0

    def _api_config_dict(self, config: Optional[UserApiConfig], user_id: str) -> Optional[Dict[str, Any]]:
        if config is None:
            return None
        config_dict = self._to_dict(config)
        extra_config = config_dict.get("extra_config")
        extra_config = dict(extra_config) if isinstance(extra_config, dict) else {}
        revision = self._api_config_revision(config)
        extra_config.pop(self._API_CONFIG_REVISION_KEY, None)
        config_dict["extra_config"] = extra_config
        config_dict["config_revision"] = revision
        if config_dict.get("api_key_encrypted"):
            try:
                config_dict["api_key"] = decrypt_sensitive(str(user_id), config_dict.pop("api_key_encrypted"))
            except Exception:
                config_dict["api_key"] = ""
                config_dict["api_key_invalid"] = True
                config_dict.pop("api_key_encrypted", None)
        else:
            config_dict.pop("api_key_encrypted", None)
            config_dict["api_key"] = ""
        return config_dict

    def get_default_api_config_with_revision(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Read the user's default API config and its write revision."""
        with self.get_session() as session:
            config = session.query(UserApiConfig).filter(
                UserApiConfig.user_id == user_id,
                UserApiConfig.is_default == True,
            ).first()
            if config is None:
                config = session.query(UserApiConfig).filter(UserApiConfig.user_id == user_id).first()
            return self._api_config_dict(config, user_id)

    def update_default_api_config_fields(
        self,
        user_id: str,
        expected_revision: int,
        expected_config_id: str,
        field_updates: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Atomically compare the config revision and patch approved fields."""
        with self.get_session() as session:
            self._lock_user_api_config_writes(session, user_id)
            config = session.query(UserApiConfig).filter(
                UserApiConfig.user_id == user_id,
                UserApiConfig.is_default == True,
            ).with_for_update().first()
            if config is None:
                config = session.query(UserApiConfig).filter(
                    UserApiConfig.user_id == user_id,
                ).with_for_update().first()

            current_revision = self._api_config_revision(config)
            current_config_id = str(config.id) if config is not None else ""
            if int(expected_revision) != current_revision or str(expected_config_id or "") != current_config_id:
                raise ApiConfigRevisionConflict(current_revision)
            if not field_updates:
                return self._api_config_dict(config, user_id) or {"config_revision": current_revision}

            if config is None:
                config = UserApiConfig(
                    user_id=user_id,
                    provider="openai",
                    name="默认AI配置",
                    is_default=True,
                    extra_config={},
                )
                session.add(config)
                session.flush()

            extra_config = dict(config.extra_config) if isinstance(config.extra_config, dict) else {}
            config_revision = current_revision + 1
            extra_config[self._API_CONFIG_REVISION_KEY] = config_revision
            for key, value in field_updates.items():
                if key == "extra_config":
                    for extra_key, extra_value in value.items():
                        if extra_value is None:
                            extra_config.pop(extra_key, None)
                        else:
                            extra_config[extra_key] = extra_value
                elif key == "api_key":
                    config.api_key_encrypted = encrypt_sensitive(str(user_id), value) if value else None
                elif key == "remove_api_key" and value:
                    config.api_key_encrypted = None
                elif key in {"provider", "name", "api_base_url", "model", "is_default"}:
                    setattr(config, key, value)
            config.extra_config = extra_config
            session.flush()
            return self._api_config_dict(config, user_id)
    
    def get_user_api_configs(self, user_id: str) -> List[Dict[str, Any]]:
        """获取用户的API配置列表"""
        with self.get_session() as session:
            configs = session.query(UserApiConfig).filter(UserApiConfig.user_id == user_id).all()
            result = []
            for c in configs:
                config_dict = self._to_dict(c)
                # 解密API密钥
                if config_dict.get('api_key_encrypted'):
                    try:
                        config_dict['api_key'] = decrypt_sensitive(str(user_id), config_dict['api_key_encrypted'])
                        del config_dict['api_key_encrypted']
                    except Exception:
                        config_dict['api_key'] = ""
                        config_dict['api_key_invalid'] = True
                result.append(config_dict)
            return result
    
    def save_user_api_config(self, user_id: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
        """保存用户API配置"""
        with self.get_session() as session:
            self._lock_user_api_config_writes(session, user_id)
            config_data = dict(config_data or {})
            config_data['user_id'] = user_id

            # The portable settings CAS addresses one user-default config by
            # identity. Keep that selector unambiguous when portable users
            # create or promote another API config. Preserve legacy Docker
            # behavior until its multi-config default policy is changed separately.
            config_id = config_data.get('id')
            if PORTABLE_MODE and config_data.get('is_default') is True:
                defaults = session.query(UserApiConfig).filter(
                    UserApiConfig.user_id == user_id,
                    UserApiConfig.is_default == True,
                )
                if config_id:
                    defaults = defaults.filter(UserApiConfig.id != config_id)
                for previous_default in defaults.with_for_update().all():
                    previous_default.is_default = False
            
            # 加密API密钥
            if 'api_key' in config_data:
                config_data['api_key_encrypted'] = encrypt_sensitive(str(user_id), config_data.pop('api_key'))
            
            if config_id:
                existing = session.query(UserApiConfig).filter(
                    UserApiConfig.id == config_id,
                    UserApiConfig.user_id == user_id
                ).first()
                if existing:
                    extra_config = config_data.get("extra_config")
                    extra_config = dict(extra_config) if isinstance(extra_config, dict) else (
                        dict(existing.extra_config) if isinstance(existing.extra_config, dict) else {}
                    )
                    extra_config[self._API_CONFIG_REVISION_KEY] = self._api_config_revision(existing) + 1
                    config_data["extra_config"] = extra_config
                    for key, value in config_data.items():
                        if hasattr(existing, key) and key != 'id':
                            setattr(existing, key, value)
                    session.flush()
                    return self._to_dict(existing)
            
            extra_config = config_data.get("extra_config")
            extra_config = dict(extra_config) if isinstance(extra_config, dict) else {}
            extra_config[self._API_CONFIG_REVISION_KEY] = 1
            config_data["extra_config"] = extra_config
            config = UserApiConfig(**{k: v for k, v in config_data.items() if k != 'id'})
            session.add(config)
            session.flush()
            config_dict = self._to_dict(config)
            if config_dict.get('api_key_encrypted'):
                try:
                    config_dict['api_key'] = decrypt_sensitive(str(user_id), config_dict['api_key_encrypted'])
                    del config_dict['api_key_encrypted']
                except Exception:
                    config_dict['api_key'] = ""
                    config_dict['api_key_invalid'] = True
            return config_dict
    
    def delete_user_api_config(self, config_id: str, user_id: str) -> bool:
        """删除用户API配置"""
        with self.get_session() as session:
            self._lock_user_api_config_writes(session, user_id)
            count = session.query(UserApiConfig).filter(
                UserApiConfig.id == config_id,
                UserApiConfig.user_id == user_id
            ).delete()
            return count > 0
    
    def get_default_api_config(self, user_id: str) -> Optional[Dict[str, Any]]:
        """获取用户默认API配置"""
        with self.get_session() as session:
            # 首先查找用户的默认配置
            config = session.query(UserApiConfig).filter(
                UserApiConfig.user_id == user_id,
                UserApiConfig.is_default == True
            ).first()
            
            if config:
                config_dict = self._to_dict(config)
                if config_dict.get('api_key_encrypted'):
                    try:
                        config_dict['api_key'] = decrypt_sensitive(str(user_id), config_dict['api_key_encrypted'])
                        del config_dict['api_key_encrypted']
                    except Exception:
                        config_dict['api_key'] = ""
                        config_dict['api_key_invalid'] = True
                return config_dict
            
            # 如果没有，返回用户的第一个配置
            config = session.query(UserApiConfig).filter(UserApiConfig.user_id == user_id).first()
            if config:
                config_dict = self._to_dict(config)
                if config_dict.get('api_key_encrypted'):
                    try:
                        config_dict['api_key'] = decrypt_sensitive(str(user_id), config_dict['api_key_encrypted'])
                        del config_dict['api_key_encrypted']
                    except Exception:
                        config_dict['api_key'] = ""
                        config_dict['api_key_invalid'] = True
                return config_dict
            
            return None
    
    # ============== 用户通知配置管理 ==============
    
    def get_user_notification_configs(self, user_id: str) -> List[Dict[str, Any]]:
        """获取用户的通知配置列表"""
        with self.get_session() as session:
            configs = session.query(UserNotificationConfig).filter(
                UserNotificationConfig.user_id == user_id,
                UserNotificationConfig.channel_type != "result_cleaning_internal",
            ).all()
            result = []
            for c in configs:
                config_dict = self._to_dict(c)
                # 解密配置
                if config_dict.get('config_encrypted'):
                    import json
                    config_dict['config'] = json.loads(
                        decrypt_sensitive(str(user_id), config_dict['config_encrypted'])
                    )
                    del config_dict['config_encrypted']
                result.append(config_dict)
            return result
    
    def save_user_notification_config(self, user_id: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
        """保存用户通知配置"""
        if config_data.get("channel_type") == "result_cleaning_internal":
            raise ValueError("内部报表状态不能作为通知渠道配置")
        with self.get_session() as session:
            config_data['user_id'] = user_id
            
            # 加密配置
            if 'config' in config_data:
                import json
                config_data['config_encrypted'] = encrypt_sensitive(
                    str(user_id), 
                    json.dumps(config_data.pop('config'))
                )
            
            config_id = config_data.get('id')
            if config_id:
                existing = session.query(UserNotificationConfig).filter(
                    UserNotificationConfig.id == config_id,
                    UserNotificationConfig.user_id == user_id,
                    UserNotificationConfig.channel_type != "result_cleaning_internal",
                ).first()
                if existing:
                    for key, value in config_data.items():
                        if hasattr(existing, key) and key != 'id':
                            setattr(existing, key, value)
                    session.flush()
                    config_dict = self._to_dict(existing)
                    if config_dict.get('config_encrypted'):
                        import json
                        config_dict['config'] = json.loads(
                            decrypt_sensitive(str(user_id), config_dict['config_encrypted'])
                        )
                        del config_dict['config_encrypted']
                    return config_dict
            
            config = UserNotificationConfig(**{k: v for k, v in config_data.items() if k != 'id'})
            session.add(config)
            session.flush()
            config_dict = self._to_dict(config)
            if config_dict.get('config_encrypted'):
                import json
                config_dict['config'] = json.loads(
                    decrypt_sensitive(str(user_id), config_dict['config_encrypted'])
                )
                del config_dict['config_encrypted']
            return config_dict
    
    def delete_user_notification_config(self, config_id: str, user_id: str) -> bool:
        """删除用户通知配置"""
        with self.get_session() as session:
            count = session.query(UserNotificationConfig).filter(
                UserNotificationConfig.id == config_id,
                UserNotificationConfig.user_id == user_id,
                UserNotificationConfig.channel_type != "result_cleaning_internal",
            ).delete()
            return count > 0
    
    # ============== 用户平台账号管理 ==============
    
    def get_user_platform_accounts(self, user_id: str) -> List[Dict[str, Any]]:
        """获取用户的平台账号列表"""
        with self.get_session() as session:
            accounts = session.query(UserPlatformAccount).filter(
                UserPlatformAccount.user_id == user_id
            ).all()
            result = []
            for a in accounts:
                account_dict = self._to_dict(a)
                # 解密Cookie
                if account_dict.get('cookies_encrypted'):
                    account_dict['cookies'] = decrypt_sensitive(str(user_id), account_dict['cookies_encrypted'])
                    del account_dict['cookies_encrypted']
                result.append(account_dict)
            return result

    @staticmethod
    def _coerce_account_datetime_fields(account_data: Dict[str, Any]) -> Dict[str, Any]:
        """Coerce ISO datetime strings before writing timestamp fields."""
        normalized = dict(account_data or {})
        for field_name in ("created_at", "last_used_at", "updated_at"):
            value = normalized.get(field_name)
            if not isinstance(value, str):
                continue
            text = value.strip()
            if not text:
                normalized[field_name] = None
                continue
            try:
                normalized[field_name] = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                # Keep original value so DB layer can raise a clear validation error.
                pass
        return normalized

    @staticmethod
    def _filter_platform_account_fields(account_data: Dict[str, Any]) -> Dict[str, Any]:
        """仅保留平台账号表支持的字段，避免扩展快照键进入 ORM 构造函数。"""
        allowed_keys = {column.name for column in UserPlatformAccount.__table__.columns}
        return {
            key: value
            for key, value in (account_data or {}).items()
            if key in allowed_keys
        }


    def save_user_platform_account(self, user_id: str, account_data: Dict[str, Any]) -> Dict[str, Any]:
        """保存用户平台账号"""
        with self.get_session() as session:
            account_data = self._coerce_account_datetime_fields(account_data)
            account_data['user_id'] = user_id
            
            # 加密Cookie
            if 'cookies' in account_data:
                account_data['cookies_encrypted'] = encrypt_sensitive(str(user_id), account_data.pop('cookies'))

            account_data = self._filter_platform_account_fields(account_data)
            
            account_id = account_data.get('id')
            if account_id:
                existing = session.query(UserPlatformAccount).filter(
                    UserPlatformAccount.id == account_id,
                    UserPlatformAccount.user_id == user_id
                ).first()
                if existing:
                    for key, value in account_data.items():
                        if hasattr(existing, key) and key != 'id':
                            setattr(existing, key, value)
                    session.flush()
                    return self._to_dict(existing)
            
            account = UserPlatformAccount(**{k: v for k, v in account_data.items() if k != 'id'})
            session.add(account)
            session.flush()
            return self._to_dict(account)
    
    def delete_user_platform_account(self, account_id: str, user_id: str) -> bool:
        """删除用户平台账号"""
        with self.get_session() as session:
            count = session.query(UserPlatformAccount).filter(
                UserPlatformAccount.id == account_id,
                UserPlatformAccount.user_id == user_id
            ).delete()
            return count > 0
    
    def update_platform_account_cookies(self, account_id: str, user_id: str, cookies: str) -> bool:
        """更新平台账号Cookie"""
        with self.get_session() as session:
            account = session.query(UserPlatformAccount).filter(
                UserPlatformAccount.id == account_id,
                UserPlatformAccount.user_id == user_id
            ).first()
            
            if account:
                account.cookies_encrypted = encrypt_sensitive(str(user_id), cookies)
                account.last_used_at = datetime.utcnow()
                return True
            return False
    
    # ============== 审计日志 ==============
    
    def log_audit(
        self, 
        user_id: str, 
        action: str, 
        resource_type: str, 
        resource_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None
    ) -> Dict[str, Any]:
        """记录审计日志"""
        with self.get_session() as session:
            log = AuditLog(
                user_id=user_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                details=details,
                ip_address=ip_address
            )
            session.add(log)
            session.flush()
            return self._to_dict(log)
    
    def get_audit_logs(
        self, 
        user_id: Optional[str] = None,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0
    ) -> List[Dict[str, Any]]:
        """获取审计日志"""
        with self.get_session() as session:
            query = session.query(AuditLog)
            
            if user_id:
                query = query.filter(AuditLog.user_id == user_id)
            if action:
                query = query.filter(AuditLog.action == action)
            if resource_type:
                query = query.filter(AuditLog.resource_type == resource_type)
            
            logs = query.order_by(AuditLog.created_at.desc()).offset(offset).limit(limit).all()
            return [self._to_dict(l) for l in logs]
