# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

admin.site.site_header = "KORDA Administrative Portal"
admin.site.site_title = "KORDA Admin"
admin.site.index_title = "System Database & Configuration Administration"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("extractor.urls")),  # Root URL maps to extractor app dashboard
]

# Serve media files locally during development (when GCS bucket is not configured)
if settings.GS_BUCKET_NAME is None:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
