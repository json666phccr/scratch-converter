# -*- coding: utf-8 -*-
"""角色编译主体：按职责组合各 mixin"""

from __future__ import annotations


from .role_base import RoleBaseMixin
from .role_statements import RoleStatementsMixin
from .role_exprs import RoleExprsMixin


class RoleBuilder(RoleBaseMixin, RoleStatementsMixin, RoleExprsMixin):
    """把一个 .scpy 模块编译成 SpriteIR。"""
