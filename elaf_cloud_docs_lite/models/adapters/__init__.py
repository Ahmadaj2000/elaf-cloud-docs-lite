"""Provider adapters of Cloud Documents Lite (Google Drive). Pro adds OneDrive/SharePoint, Dropbox
and S3 through the ``elaf.cloud.provider`` registry."""
from .base import CloudAdapter  # noqa: F401
from .gdrive import GoogleDriveAdapter  # noqa: F401
