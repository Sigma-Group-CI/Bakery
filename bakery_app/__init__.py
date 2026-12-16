"""
<summary>
Bakery, a desktop client for SQL Server on Debian family Linux: saved
connections, a query editor, a table browser and a restore from .bak that
copes with a server running in a Docker container. This package holds the
data file model, the pure T-SQL builders, the Docker helper, the database
session and the PyQt6 interface.
</summary>
<remarks>
Copyright 2026 Rob Ford. Free software under the GNU General Public License,
version 3 or any later version; see the LICENSE file in the project root.
__version__ is "dev" in source. The build script stamps the real version
into the staged copy and refuses to build if this placeholder has moved.
</remarks>
"""

__version__ = "dev"
APP_NAME = "Bakery"
APP_ID = "bakery"
