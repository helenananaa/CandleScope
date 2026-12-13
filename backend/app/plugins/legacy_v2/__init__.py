"""What the retired Platform v2 installer left on disk, read-only (ADR-PLUGIN-001 P4).

Nothing here installs, activates or runs a v2 package. The plugin center's
predecessor reader uses these models to list a v2 install and to verify it as
a marketplace migration source.
"""

from .bundle import VerifiedPlatformBundle, inspect_platform_bundle, verify_platform_bundle
from .errors import PlatformBundleError, PlatformInstallerBaseError, PlatformInstallerError

__all__ = [
    "PlatformBundleError",
    "PlatformInstallerBaseError",
    "PlatformInstallerError",
    "VerifiedPlatformBundle",
    "inspect_platform_bundle",
    "verify_platform_bundle",
]
