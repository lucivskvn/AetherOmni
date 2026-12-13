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

"""Shared logger name for the whole view layer.

Leaf module: ``view_authz``/``view_guards`` are imported BY ``view_common``,
so they cannot source the logger name from ``view_common`` without a
circular import, and sourcing it from the ``extractor.views`` package
``__init__`` barrel closes an import cycle through every view module.
Keeping the constant here — a module that imports nothing from the views
package — lets all view modules share one logger name acyclically.
Consumers read it via ``view_common.VIEWS_LOGGER_NAME`` or import this
leaf directly.
"""

from __future__ import annotations

VIEWS_LOGGER_NAME = "extractor.views"
