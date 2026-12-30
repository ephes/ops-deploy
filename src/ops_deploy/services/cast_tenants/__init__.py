"""cast_tenants: one django-cast site per customer on a shared release, set up by orders.

:func:`deploy_cast_tenants` prepares the host. Everything about a single site
happens on the host itself, in the ``cast-tenants`` command
(:mod:`ops_deploy.services.cast_tenants.cli`), whoever asks for it.
"""

from ops_deploy.services.cast_tenants.config import (
    CastTenantsConfig,
    HostSettings,
    MediahelmAccess,
    Order,
    SourceDir,
    StatusEndpointConfig,
    Tenant,
    VoxhelmConfig,
)
from ops_deploy.services.cast_tenants.deploy import deploy_cast_tenants

__all__ = [
    "CastTenantsConfig",
    "HostSettings",
    "MediahelmAccess",
    "Order",
    "SourceDir",
    "StatusEndpointConfig",
    "Tenant",
    "VoxhelmConfig",
    "deploy_cast_tenants",
]
