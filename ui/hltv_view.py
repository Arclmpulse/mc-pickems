"""
HLTV Pick'Em view for CS Swiss stages (Stage 1, Stage 2, Stage 3).

Layout mirrors the HLTV / CS2 Major Pick'Em screen:
  - 3 segmented sub-tabs: Stage 1 | Stage 2 | Stage 3
  - Centered title + score / lock status bar
  - 16-team logo pool row (real teams, or recessed empty tiles until unlocked)
  - Two side-by-side drop zones:
      * 3 : 0 - ADVANCED     (2 slots, green theme)
      * 0 : 3 - ELIMINATED   (2 slots, red theme)
  - Full-width bottom drop zone:
      * 3:1 OR 3:2 ADVANCED  (6 slots, slate theme)

Supports both drag-and-drop (pool → slot, slot ↔ slot, drag out to clear)
and click-to-place (click pool team → click slot; click or right-click slot to clear).
"""

import json
from pathlib import Path
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, QMimeData, QPoint, pyqtSignal
from PyQt6.QtGui import QDrag, QPixmap, QPainter
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from data.manager import TournamentManager
from engine.hltv import HLTV_CATEGORIES, HLTV_SLOT_COUNTS, evaluate_hltv_slot
from engine.swiss import TeamRecord
from ui.utils import ElidedLabel, find_local_logo, load_logo, set_prop


_MIME_TYPE = "application/x-hltv-pickem-team"


def _dimmed_pixmap(pm: QPixmap, opacity: float = 0.28) -> QPixmap:
    """Return a copy of pm rendered at reduced opacity (avoids nested QGraphicsOpacityEffect)."""
    out = QPixmap(pm.size())
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setOpacity(opacity)
    painter.drawPixmap(0, 0, pm)
    painter.end()
    return out


def _team_initials(name: str) -> str:
    parts = [p for p in name.split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return name[:3].upper()


# ── Pool Team Tile ────────────────────────────────────────────────────────────

class _PoolTeamTile(QFrame):
    """One square tile in the 16-team pool row."""

    team_clicked = pyqtSignal(str)  # team_id

    def __init__(
        self,
        team: Optional[dict],
        cache_dir: Path,
        placed: bool,
        selected: bool,
        locked: bool,
        record: Optional[TeamRecord],
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.team = team
        self.team_id: Optional[str] = team["id"] if team else None
        self._placed = placed
        self._locked = locked
        self._drag_start: Optional[QPoint] = None
        self._logo_pm: Optional[QPixmap] = None

        self.setObjectName("hltv-pool-tile")
        self.setFixedSize(56, 56)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        if not team:
            set_prop(self, "state", "empty")
            return

        # Determine visual state
        if locked:
            state = "placed" if placed else "locked"
        elif selected:
            state = "selected"
        elif placed:
            state = "placed"
        else:
            state = "available"
        set_prop(self, "state", state)

        if not locked:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

        # Tooltip with live actual record if any matches played
        tip = team.get("name", team["id"])
        if record and (record.wins > 0 or record.losses > 0):
            tip += f"  ({record.wins}-{record.losses})"
        if placed:
            tip += "  ·  Placed"
        self.setToolTip(tip)

        # Logo or initials
        logo_path = find_local_logo(cache_dir, team["id"])
        pm = load_logo(logo_path, 36) if logo_path else None
        self._logo_pm = pm

        if pm:
            lbl = QLabel()
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setPixmap(_dimmed_pixmap(pm, 0.28) if placed else pm)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(lbl)
        else:
            lbl = QLabel(_team_initials(team.get("name", team["id"])))
            lbl.setObjectName("hltv-tile-initials")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            if placed:
                lbl.setStyleSheet("color: #484f58;")
            layout.addWidget(lbl)

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.team_id
            and not self._locked
        ):
            self._drag_start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (
            self._drag_start is not None
            and self.team_id
            and not self._locked
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            dist = (event.position().toPoint() - self._drag_start).manhattanLength()
            if dist >= QApplication.startDragDistance():
                self._drag_start = None
                self._start_drag()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._drag_start is not None
            and self.team_id
            and not self._locked
        ):
            self._drag_start = None
            self.team_clicked.emit(self.team_id)
        super().mouseReleaseEvent(event)

    def _start_drag(self) -> None:
        drag = QDrag(self)
        mime = QMimeData()
        payload = json.dumps({"source": "pool", "team_id": self.team_id}).encode("utf-8")
        mime.setData(_MIME_TYPE, payload)
        drag.setMimeData(mime)

        if self._logo_pm:
            drag.setPixmap(self._logo_pm)
            drag.setHotSpot(QPoint(self._logo_pm.width() // 2, self._logo_pm.height() // 2))
        drag.exec(Qt.DropAction.MoveAction)


# ── Pick Drop Slot ────────────────────────────────────────────────────────────

class _PickSlot(QFrame):
    """A single square drop/click slot inside one of the three Pick'Em boxes."""

    slot_clicked = pyqtSignal(str, int)                 # category, slot_idx
    slot_cleared = pyqtSignal(str, int)                 # category, slot_idx
    team_dropped = pyqtSignal(str, int, str)            # dst_cat, dst_idx, team_id
    slot_swapped = pyqtSignal(str, int, str, int)       # src_cat, src_idx, dst_cat, dst_idx

    def __init__(
        self,
        category: str,
        slot_idx: int,
        team: Optional[dict],
        outcome: str,
        record: Optional[TeamRecord],
        locked: bool,
        cache_dir: Path,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.category = category
        self.slot_idx = slot_idx
        self.team = team
        self.team_id: Optional[str] = team["id"] if team else None
        self._locked = locked
        self._drag_start: Optional[QPoint] = None
        self._logo_pm: Optional[QPixmap] = None

        self.setObjectName("hltv-drop-slot")
        self.setFixedSize(92, 92)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAcceptDrops(not locked)

        set_prop(self, "category", category)
        set_prop(self, "dragover", "false")

        if not team:
            set_prop(self, "state", "empty")
            if not locked:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            return

        if outcome in ("correct", "wrong"):
            set_prop(self, "state", outcome)
        else:
            set_prop(self, "state", "filled")

        if not locked:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

        # Tooltip
        tip = team.get("name", team["id"])
        if record and (record.wins > 0 or record.losses > 0):
            tip += f"  ({record.wins}-{record.losses})"
        if outcome == "correct":
            tip += "  ·  Correct (+1 pt)"
        elif outcome == "wrong":
            tip += "  ·  Incorrect (0 pts)"
        elif not locked:
            tip += "  ·  Click or drag out to remove"
        self.setToolTip(tip)

        # Main vertical content: logo + short name
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 12, 6, 6)
        layout.setSpacing(3)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        logo_path = find_local_logo(cache_dir, team["id"])
        pm = load_logo(logo_path, 46) if logo_path else None
        self._logo_pm = pm

        if pm:
            logo_lbl = QLabel()
            logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            logo_lbl.setPixmap(pm)
            logo_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(logo_lbl)
        else:
            init_lbl = QLabel(_team_initials(team.get("name", team["id"])))
            init_lbl.setObjectName("hltv-slot-initials")
            init_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            init_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(init_lbl)

        name_lbl = ElidedLabel(team.get("name", team["id"]))
        name_lbl.setObjectName("hltv-slot-team-name")
        name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        name_lbl.setFixedWidth(80)
        name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(name_lbl)

        # Floating top-left live W-L record badge (when matches exist)
        if record and (record.wins > 0 or record.losses > 0):
            rec_lbl = QLabel(f"{record.wins}-{record.losses}", self)
            rec_lbl.setObjectName("hltv-slot-record")
            rec_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            rec_lbl.adjustSize()
            rec_lbl.move(5, 4)

        # Floating top-right outcome badge (✓ or ✕)
        if outcome in ("correct", "wrong"):
            badge = QLabel("✓" if outcome == "correct" else "✕", self)
            badge.setObjectName("hltv-slot-badge")
            set_prop(badge, "outcome", outcome)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setFixedSize(18, 18)
            badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            badge.move(self.width() - 22, 4)

    # ── Mouse / Drag source ───────────────────────────────────────────────────

    def mousePressEvent(self, event) -> None:
        if self._locked:
            return super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.RightButton and self.team_id:
            self.slot_cleared.emit(self.category, self.slot_idx)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (
            self._drag_start is not None
            and self.team_id
            and not self._locked
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            dist = (event.position().toPoint() - self._drag_start).manhattanLength()
            if dist >= QApplication.startDragDistance():
                self._drag_start = None
                self._start_drag()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._drag_start is not None
            and not self._locked
        ):
            self._drag_start = None
            self.slot_clicked.emit(self.category, self.slot_idx)
        super().mouseReleaseEvent(event)

    def _start_drag(self) -> None:
        drag = QDrag(self)
        mime = QMimeData()
        payload = json.dumps({
            "source": "slot",
            "category": self.category,
            "index": self.slot_idx,
            "team_id": self.team_id,
        }).encode("utf-8")
        mime.setData(_MIME_TYPE, payload)
        drag.setMimeData(mime)

        if self._logo_pm:
            drag.setPixmap(self._logo_pm)
            drag.setHotSpot(QPoint(self._logo_pm.width() // 2, self._logo_pm.height() // 2))

        action = drag.exec(Qt.DropAction.MoveAction)
        if action == Qt.DropAction.IgnoreAction:
            # Dragged out of slot and dropped nowhere → remove from slot
            self.slot_cleared.emit(self.category, self.slot_idx)

    # ── Drag target ───────────────────────────────────────────────────────────

    def dragEnterEvent(self, event) -> None:
        if not self._locked and event.mimeData().hasFormat(_MIME_TYPE):
            event.acceptProposedAction()
            set_prop(self, "dragover", "true")
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        set_prop(self, "dragover", "false")
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        set_prop(self, "dragover", "false")
        if self._locked or not event.mimeData().hasFormat(_MIME_TYPE):
            event.ignore()
            return
        try:
            data = json.loads(bytes(event.mimeData().data(_MIME_TYPE)).decode("utf-8"))
        except Exception:
            event.ignore()
            return

        source = data.get("source")
        if source == "pool":
            tid = data.get("team_id")
            if tid:
                event.acceptProposedAction()
                self.team_dropped.emit(self.category, self.slot_idx, tid)
                return
        elif source == "slot":
            src_cat = data.get("category")
            src_idx = data.get("index")
            if src_cat is not None and isinstance(src_idx, int):
                event.acceptProposedAction()
                if src_cat != self.category or src_idx != self.slot_idx:
                    self.slot_swapped.emit(src_cat, src_idx, self.category, self.slot_idx)
                return
        event.ignore()


# ── Main HLTV View ────────────────────────────────────────────────────────────

class HLTVView(QWidget):
    """Top-level view for the HLTV tab (contains Stage 1 / 2 / 3 sub-tabs)."""

    state_changed = pyqtSignal()

    def __init__(
        self,
        manager: TournamentManager,
        cache_dir: Path,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.manager = manager
        self.cache_dir = cache_dir
        self._hltv_stages: List[dict] = self.manager.get_hltv_stages()
        self._active_sub_idx: int = 0
        self._selected_team_id: Optional[str] = None
        self._sub_tab_buttons: List[QPushButton] = []

        self._setup_ui()
        self.refresh()

    # ── Static layout scaffolding ─────────────────────────────────────────────

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        outer.addWidget(scroll, 1)

        canvas = QWidget()
        canvas.setObjectName("hltv-canvas")
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(28, 22, 28, 28)
        canvas_layout.setSpacing(0)
        canvas_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        # Centered fixed-max-width content column (matches 16-tile row width cleanly)
        self._content = QWidget()
        self._content.setObjectName("hltv-content")
        self._content.setFixedWidth(1024)
        content_layout = QVBoxLayout(self._content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(20)
        canvas_layout.addWidget(self._content)

        # 1. Segmented 3-stage sub-tab bar
        sub_bar = QFrame()
        sub_bar.setObjectName("hltv-subtab-bar")
        sub_bar_layout = QHBoxLayout(sub_bar)
        sub_bar_layout.setContentsMargins(4, 4, 4, 4)
        sub_bar_layout.setSpacing(4)

        for i, stg in enumerate(self._hltv_stages):
            btn = QPushButton(stg.get("name", f"Stage {i + 1}"))
            btn.setObjectName("hltv-subtab-btn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _c, idx=i: self._switch_sub_stage(idx))
            sub_bar_layout.addWidget(btn, 1)
            self._sub_tab_buttons.append(btn)

        content_layout.addWidget(sub_bar)

        # 2. Title + score / status row
        header_box = QWidget()
        header_layout = QVBoxLayout(header_box)
        header_layout.setContentsMargins(0, 6, 0, 2)
        header_layout.setSpacing(6)
        header_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._title_lbl = QLabel("Stage 1 Pick'Em")
        self._title_lbl.setObjectName("hltv-title")
        self._title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(self._title_lbl)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(10)
        status_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._status_lbl = QLabel()
        self._status_lbl.setObjectName("hltv-status-label")
        status_row.addWidget(self._status_lbl)

        self._lock_badge = QLabel("🔒 Locked")
        self._lock_badge.setObjectName("hltv-lock-badge")
        self._lock_badge.setVisible(False)
        status_row.addWidget(self._lock_badge)

        self._clear_btn = QPushButton("Clear Stage")
        self._clear_btn.setObjectName("hltv-clear-btn")
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.clicked.connect(self._on_clear_stage)
        self._clear_btn.setVisible(False)
        status_row.addWidget(self._clear_btn)

        header_layout.addLayout(status_row)
        content_layout.addWidget(header_box)

        # 3. 16-Team Pool Row
        pool_container = QWidget()
        self._pool_layout = QHBoxLayout(pool_container)
        self._pool_layout.setContentsMargins(0, 4, 0, 8)
        self._pool_layout.setSpacing(8)
        self._pool_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        content_layout.addWidget(pool_container)

        # 4. Middle Row: 3:0 Advanced (left) + 0:3 Eliminated (right)
        mid_row = QHBoxLayout()
        mid_row.setContentsMargins(0, 4, 0, 0)
        mid_row.setSpacing(28)

        self._zone_30_frame, self._zone_30_slots_layout = self._build_zone_panel(
            zone_prop="3-0",
            label_text="3 : 0 - ADVANCED",
            label_prop="3-0",
            slot_spacing=20,
        )
        mid_row.addWidget(self._zone_30_frame, 1)

        self._zone_03_frame, self._zone_03_slots_layout = self._build_zone_panel(
            zone_prop="0-3",
            label_text="0 : 3 - ELIMINATED",
            label_prop="0-3",
            slot_spacing=20,
        )
        mid_row.addWidget(self._zone_03_frame, 1)

        content_layout.addLayout(mid_row)

        # 5. Bottom Row: 3:1 or 3:2 Advanced (6 slots)
        self._zone_adv_frame, self._zone_adv_slots_layout = self._build_zone_panel(
            zone_prop="advance",
            label_text="3:1 OR 3:2 ADVANCED",
            label_prop="advance",
            slot_spacing=18,
        )
        content_layout.addWidget(self._zone_adv_frame)

        # Subtle hint line at bottom
        self._hint_lbl = QLabel(
            "Drag teams into slots (or click a team, then click a slot). Click or right-click a filled slot to remove."
        )
        self._hint_lbl.setObjectName("hltv-hint-label")
        self._hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        content_layout.addWidget(self._hint_lbl)

        scroll.setWidget(canvas)

    def _build_zone_panel(
        self,
        zone_prop: str,
        label_text: str,
        label_prop: str,
        slot_spacing: int,
    ):
        panel = QFrame()
        panel.setObjectName("hltv-zone-panel")
        panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        set_prop(panel, "zone", zone_prop)

        v = QVBoxLayout(panel)
        v.setContentsMargins(20, 22, 20, 16)
        v.setSpacing(14)
        v.setAlignment(Qt.AlignmentFlag.AlignCenter)

        slots_row = QHBoxLayout()
        slots_row.setContentsMargins(0, 0, 0, 0)
        slots_row.setSpacing(slot_spacing)
        slots_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.addLayout(slots_row)

        lbl = QLabel(label_text)
        lbl.setObjectName("hltv-zone-label")
        set_prop(lbl, "zone", label_prop)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.addWidget(lbl)

        return panel, slots_row

    # ── Sub-stage navigation ──────────────────────────────────────────────────

    def _current_stage_config(self) -> Optional[dict]:
        if 0 <= self._active_sub_idx < len(self._hltv_stages):
            return self._hltv_stages[self._active_sub_idx]
        return None

    def _switch_sub_stage(self, idx: int) -> None:
        if idx == self._active_sub_idx:
            return
        self._active_sub_idx = idx
        self._selected_team_id = None
        self.refresh()

    # ── Refresh / render ──────────────────────────────────────────────────────

    @staticmethod
    def _clear_layout(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def refresh(self) -> None:
        self._hltv_stages = self.manager.get_hltv_stages()
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return

        stage_id = stage_cfg["id"]
        stage_name = stage_cfg.get("name", stage_id)

        # Update sub-tab active styling & labels
        for i, btn in enumerate(self._sub_tab_buttons):
            set_prop(btn, "active", "true" if i == self._active_sub_idx else "false")
            stg = self._hltv_stages[i]
            sid = stg["id"]
            sname = stg.get("name", f"Stage {i + 1}")
            c, t = self.manager.get_hltv_stage_score(sid)
            if t > 0:
                btn.setText(f"{sname}  ({c}/{t})")
            else:
                btn.setText(sname)

        # Fetch state for active sub-stage
        pool_teams = self.manager.get_hltv_stage_teams(stage_id)
        picks = self.manager.get_hltv_picks(stage_id)
        locked = self.manager.is_hltv_stage_locked(stage_id)
        actual_state = self.manager.compute_actual_swiss_state(stage_id)
        actual_teams: Dict[str, TeamRecord] = actual_state.teams if actual_state else {}

        # Map team_id -> team dict for quick slot lookup
        team_lookup: Dict[str, dict] = {}
        for t in pool_teams:
            if t:
                team_lookup[t["id"]] = t
        # Also include any resolved teams from actual_teams in case a pick was made earlier
        for tid, rec in actual_teams.items():
            if tid not in team_lookup:
                team_lookup[tid] = {
                    "id": rec.team_id,
                    "name": rec.name,
                    "seed": rec.initial_seed,
                    "logo_url": rec.logo_url or "",
                }

        placed_ids = {
            tid
            for cat in HLTV_CATEGORIES
            for tid in picks[cat]
            if tid
        }
        picked_count = len(placed_ids)

        if self._selected_team_id and (locked or self._selected_team_id not in team_lookup):
            self._selected_team_id = None

        # Header title & score status
        self._title_lbl.setText(f"{stage_name} Pick'Em")

        stage_c, stage_t = self.manager.get_hltv_stage_score(stage_id)
        total_c, total_t, _ = self.manager.get_hltv_accuracy_stats()

        has_any_pool_team = any(t is not None for t in pool_teams)
        if not has_any_pool_team:
            prev_name = self._hltv_stages[self._active_sub_idx - 1].get("name", "previous stage") if self._active_sub_idx > 0 else "previous stage"
            self._status_lbl.setText(
                f"<span style='color: #8b949e;'>Waiting for {prev_name} to finish</span>"
            )
        elif stage_t > 0:
            self._status_lbl.setText(
                f"<span style='color: #8b949e;'>Stage Score:</span> "
                f"<span style='color: #3fb950; font-weight: 700;'>{stage_c}</span>"
                f"<span style='color: #8b949e;'> / 10</span>"
                f"<span style='color: #484f58;'> ({stage_t} decided)</span>"
                f"  <span style='color: #30363d;'>·</span>  "
                f"<span style='color: #8b949e;'>Picked: {picked_count}/10</span>"
                f"  <span style='color: #30363d;'>·</span>  "
                f"<span style='color: #8b949e;'>HLTV Total:</span> "
                f"<span style='color: #e6edf3; font-weight: 600;'>{total_c}/{total_t}</span>"
                f"<span style='color: #484f58;'> (max 30)</span>"
            )
        else:
            self._status_lbl.setText(
                f"<span style='color: #8b949e;'>Picked:</span> "
                f"<span style='color: #e6edf3; font-weight: 600;'>{picked_count} / 10</span>"
                f"  <span style='color: #30363d;'>·</span>  "
                f"<span style='color: #8b949e;'>10 pts eligible per stage (30 total)</span>"
            )

        self._lock_badge.setVisible(locked)
        self._clear_btn.setVisible(not locked and picked_count > 0)
        self._hint_lbl.setVisible(not locked and has_any_pool_team)

        # Populate 16-team pool row
        self._clear_layout(self._pool_layout)
        for team in pool_teams:
            tid = team["id"] if team else None
            tile = _PoolTeamTile(
                team=team,
                cache_dir=self.cache_dir,
                placed=(tid in placed_ids) if tid else False,
                selected=(tid == self._selected_team_id) if tid else False,
                locked=locked,
                record=actual_teams.get(tid) if tid else None,
            )
            tile.team_clicked.connect(self._on_pool_team_clicked)
            self._pool_layout.addWidget(tile)

        # Populate drop zones
        zone_layouts = {
            "3-0": self._zone_30_slots_layout,
            "0-3": self._zone_03_slots_layout,
            "advance": self._zone_adv_slots_layout,
        }
        for cat, layout in zone_layouts.items():
            self._clear_layout(layout)
            for idx in range(HLTV_SLOT_COUNTS[cat]):
                tid = picks[cat][idx]
                team_dict = team_lookup.get(tid) if tid else None
                rec = actual_teams.get(tid) if tid else None
                outcome = evaluate_hltv_slot(cat, tid, actual_teams)
                slot = _PickSlot(
                    category=cat,
                    slot_idx=idx,
                    team=team_dict,
                    outcome=outcome,
                    record=rec,
                    locked=locked,
                    cache_dir=self.cache_dir,
                )
                slot.slot_clicked.connect(self._on_slot_clicked)
                slot.slot_cleared.connect(self._on_slot_cleared)
                slot.team_dropped.connect(self._on_team_dropped)
                slot.slot_swapped.connect(self._on_slot_swapped)
                layout.addWidget(slot)

    # ── Interaction handlers ──────────────────────────────────────────────────

    def _on_pool_team_clicked(self, team_id: str) -> None:
        if self._selected_team_id == team_id:
            self._selected_team_id = None
        else:
            self._selected_team_id = team_id
        self.refresh()

    def _on_slot_clicked(self, category: str, slot_idx: int) -> None:
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return
        stage_id = stage_cfg["id"]
        if self.manager.is_hltv_stage_locked(stage_id):
            return

        if self._selected_team_id:
            tid = self._selected_team_id
            self._selected_team_id = None
            if self.manager.set_hltv_slot(stage_id, category, slot_idx, tid):
                self.state_changed.emit()
        else:
            picks = self.manager.get_hltv_picks(stage_id)
            if picks[category][slot_idx]:
                if self.manager.set_hltv_slot(stage_id, category, slot_idx, None):
                    self.state_changed.emit()

    def _on_slot_cleared(self, category: str, slot_idx: int) -> None:
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return
        if self.manager.set_hltv_slot(stage_cfg["id"], category, slot_idx, None):
            self.state_changed.emit()

    def _on_team_dropped(self, dst_cat: str, dst_idx: int, team_id: str) -> None:
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return
        self._selected_team_id = None
        if self.manager.set_hltv_slot(stage_cfg["id"], dst_cat, dst_idx, team_id):
            self.state_changed.emit()

    def _on_slot_swapped(
        self, src_cat: str, src_idx: int, dst_cat: str, dst_idx: int
    ) -> None:
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return
        self._selected_team_id = None
        if self.manager.swap_hltv_slots(
            stage_cfg["id"], src_cat, src_idx, dst_cat, dst_idx
        ):
            self.state_changed.emit()

    def _on_clear_stage(self) -> None:
        stage_cfg = self._current_stage_config()
        if not stage_cfg:
            return
        self._selected_team_id = None
        if self.manager.clear_hltv_stage(stage_cfg["id"]):
            self.state_changed.emit()
