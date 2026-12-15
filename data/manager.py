"""
TournamentManager — coordinates data loading, state computation,
pick persistence, and auto-watching results.json for changes.
"""

import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from PyQt6.QtCore import QObject, pyqtSignal, QFileSystemWatcher

from engine.swiss import (
    compute_swiss_state, SwissState, MatchInfo, get_final_standings
)
from engine.hltv import (
    HLTV_CATEGORIES, HLTV_SLOT_COUNTS, is_placeholder_team_id,
    empty_hltv_stage_picks, normalize_hltv_stage_picks, score_hltv_stage,
)
from engine.bracket import compute_bracket_state, BracketState
from engine.double_elim import compute_double_elim_state, DoubleElimState
from engine.group_stage import compute_group_state, GroupState, score_group_picks, score_gsl_group_picks
from engine.wc_bracket import compute_wc_bracket_state, WCBracketState


StageState = Union[SwissState, BracketState, DoubleElimState, GroupState, WCBracketState]


class TournamentManager(QObject):
    """
    Manages one tournament directory.

    Directory layout expected:
        <dir>/tournament.json   — team / stage definitions (edit once per event)
        <dir>/results.json      — match results (you edit this at end of day)

    Picks are saved in the `saves_dir` as  <tournament_id>_picks.json.
    """

    state_changed = pyqtSignal()  # emitted when results or picks change

    # Class-level cache of tournament accuracy stats: tournament_dir_path -> (correct, total)
    _other_accuracy_cache = {}

    def __init__(self, tournament_dir: str, saves_dir: str, watch: bool = True, parent=None):
        super().__init__(parent)
        self.tournament_dir = Path(tournament_dir)
        self.saves_dir = Path(saves_dir)
        self.saves_dir.mkdir(parents=True, exist_ok=True)

        self._tournament: dict = {}
        self._results: dict = {}
        # match_id → {"picked": team_id, "locked": bool}
        self._picks: dict = {}

        if watch:
            self._watcher = QFileSystemWatcher(self)
            self._watcher.fileChanged.connect(self._on_results_file_changed)
            self._watcher.directoryChanged.connect(self._on_directory_changed)
        else:
            self._watcher = None

        self._stage_state_cache = {}
        self._actual_swiss_cache = {}
        self._actual_results = {}
        self._load_all(watch=watch)

    def _clear_cache(self) -> None:
        self._stage_state_cache.clear()
        self._actual_swiss_cache.clear()
        self._actual_results.clear()

    # ── Loading / saving ─────────────────────────────────────────────────────

    def _load_all(self, watch: bool = True) -> None:
        self._clear_cache()
        self._load_tournament()
        self._load_picks()
        self._load_results()
        self._lock_picks_from_results()
        self._save_picks()
        if watch:
            self._setup_watcher()
        self.update_cache()

    def _load_tournament(self) -> None:
        path = self.tournament_dir / "tournament.json"
        with open(path, encoding="utf-8") as f:
            self._tournament = json.load(f)
        self._fill_missing_logo_urls()

    def _fill_missing_logo_urls(self) -> None:
        """Scan current and other tournament directories to find and copy missing team logo_urls."""
        missing_ids = set()
        for stage in self._tournament.get("stages", []):
            for team in stage.get("teams", []):
                if not team.get("logo_url"):
                    missing_ids.add(team["id"])

        if not missing_ids:
            return

        discovered = {}
        # First, scan current tournament stages for logos
        for stage in self._tournament.get("stages", []):
            for team in stage.get("teams", []):
                tid = team["id"]
                if team.get("logo_url"):
                    discovered[tid] = team["logo_url"]

        # Then, scan other tournaments
        parent_dir = self.tournament_dir.parent
        if parent_dir.exists():
            for d in parent_dir.iterdir():
                if d.is_dir() and d != self.tournament_dir:
                    t_json = d / "tournament.json"
                    if t_json.exists():
                        try:
                            with open(t_json, encoding="utf-8") as f:
                                other_t = json.load(f)
                            for stage in other_t.get("stages", []):
                                for team in stage.get("teams", []):
                                    tid = team["id"]
                                    if tid in missing_ids and team.get("logo_url"):
                                        discovered[tid] = team["logo_url"]
                        except Exception:
                            pass

        # Populate missing logo_urls
        for stage in self._tournament.get("stages", []):
            for team in stage.get("teams", []):
                tid = team["id"]
                if not team.get("logo_url") and tid in discovered:
                    team["logo_url"] = discovered[tid]

    def _load_results(self) -> None:
        path = self.tournament_dir / "results.json"
        if path.exists():
            try:
                with open(path, encoding="utf-8") as f:
                    self._results = json.load(f)
            except (json.JSONDecodeError, IOError):
                self._results = {}
        else:
            self._results = {}

    def _save_picks(self) -> None:
        with open(self._picks_path, "w", encoding="utf-8") as f:
            json.dump(self._picks, f, indent=2)

    def _load_picks(self) -> None:
        if self._picks_path.exists():
            try:
                with open(self._picks_path, encoding="utf-8") as f:
                    self._picks = json.load(f)
            except (json.JSONDecodeError, IOError):
                self._picks = {}
        else:
            self._picks = {}

    @property
    def _picks_path(self) -> Path:
        tid = self._tournament.get("id", "unknown")
        return self.saves_dir / f"{tid}_picks.json"

    # ── File watching ────────────────────────────────────────────────────────

    def _setup_watcher(self) -> None:
        # Watch the directory so we detect results.json being created
        dir_str = str(self.tournament_dir)
        if dir_str not in self._watcher.directories():
            self._watcher.addPath(dir_str)

        results_str = str(self.tournament_dir / "results.json")
        if os.path.exists(results_str) and results_str not in self._watcher.files():
            self._watcher.addPath(results_str)

    def _on_results_file_changed(self, path: str) -> None:
        """Called when results.json is modified (or replaced by atomic save)."""
        self._clear_cache()
        self._load_results()
        self._lock_picks_from_results()
        self._save_picks()
        self.update_cache()
        # Some editors do atomic rename, removing the inode — re-add to watcher
        if self._watcher and path not in self._watcher.files():
            self._watcher.addPath(path)
        self.state_changed.emit()

    def _on_directory_changed(self, path: str) -> None:
        """Called when the tournament directory changes (results.json created)."""
        results_str = str(self.tournament_dir / "results.json")
        if os.path.exists(results_str) and results_str not in self._watcher.files():
            self._watcher.addPath(results_str)
            self._on_results_file_changed(results_str)

    # ── State computation ────────────────────────────────────────────────────

    def compute_stage_state(self, stage_config: dict) -> Optional[StageState]:
        """
        Compute the full bracket state for a stage, resolving any dynamic qualifiers first.
        """
        stage_id = stage_config["id"]
        if stage_id in self._stage_state_cache:
            return self._stage_state_cache[stage_id]

        stage_type = stage_config["type"]

        state = None
        if stage_type == "swiss":
            teams = stage_config.get("teams", [])
            resolved_teams = self._resolve_dynamic_teams(teams)
            state = self._compute_swiss(stage_id, resolved_teams, stage_config)
        elif stage_type == "single_elim":
            teams = stage_config.get("teams", [])
            resolved_teams = self._resolve_dynamic_teams(teams)
            state = self._compute_bracket(stage_id, resolved_teams)
        elif stage_type == "double_elim":
            teams = stage_config.get("teams", [])
            resolved_teams = self._resolve_dynamic_teams(teams)
            state = self._compute_double_elim(stage_id, resolved_teams, stage_config)
        elif stage_type in ("group_stage", "gsl_groups"):
            state = self._compute_group_stage(stage_id, stage_config)
        elif stage_type == "wc_bracket":
            teams = stage_config.get("teams", [])
            resolved_teams = self._resolve_wc_teams(teams)
            state = self._compute_wc_bracket(stage_id, resolved_teams)

        if state is not None:
            self._stage_state_cache[stage_id] = state
        return state

    def _resolve_playin_winner(self) -> Optional[dict]:
        playin_stage = next((s for s in self.stages if s["id"] == "playin"), None)
        if not playin_stage:
            return None
        state = self._compute_double_elim("playin", playin_stage["teams"], playin_stage)
        gf_match = next((m for r in state.rounds for m in r if m.bracket_half == "Final"), None)
        if gf_match and gf_match.winner_id:
            for team in playin_stage["teams"]:
                if team["id"] == gf_match.winner_id:
                    return team
        return None

    def _resolve_dynamic_teams(self, teams: List[dict]) -> List[dict]:
        resolved_teams = []
        for team in teams:
            tid = team["id"]
            if tid == "playin_winner":
                winner_team = self._resolve_playin_winner()
                if winner_team:
                    resolved_teams.append({
                        "id": winner_team["id"],
                        "name": winner_team["name"],
                        "seed": team["seed"],
                        "logo_url": winner_team.get("logo_url", "")
                    })
                    continue
            elif "_adv" in tid:
                parts = tid.split("_adv")
                if len(parts) == 2 and parts[1].isdigit():
                    prev_stage_id = parts[0]
                    idx = int(parts[1]) - 1  # 0-indexed
                    prev_stage = next((s for s in self.stages if s["id"] == prev_stage_id), None)
                    if prev_stage:
                        # Recursively compute preceding stage
                        state = self.compute_stage_state(prev_stage)
                        if state:
                            advancing = self._get_advancing_teams_from_state(state)
                            if idx < len(advancing):
                                resolved_teams.append({
                                    "id": advancing[idx]["id"],
                                    "name": advancing[idx]["name"],
                                    "seed": team["seed"],
                                    "logo_url": advancing[idx].get("logo_url", "")
                                })
                                continue
            resolved_teams.append(team)
        return resolved_teams

    def _get_advancing_teams_from_state(self, state: StageState) -> List[dict]:
        advancing = []
        if isinstance(state, SwissState):
            # Sort Swiss advanced teams: fewer losses, then higher Buchholz, then better seed
            swiss_adv = [t for t in state.teams.values() if t.status == "advanced"]
            swiss_adv.sort(key=lambda t: (t.losses, -t.buchholz, t.initial_seed))
            for t in swiss_adv:
                advancing.append({
                    "id": t.team_id,
                    "name": t.name,
                    "logo_url": t.logo_url or ""
                })
        elif isinstance(state, DoubleElimState):
            gf_match = next((m for r in state.rounds for m in r if m.bracket_half == "Final"), None)
            if gf_match and gf_match.winner_id:
                winner_id = gf_match.winner_id
                team_record = state.teams.get(winner_id)
                if team_record:
                    advancing.append({
                        "id": team_record.team_id,
                        "name": team_record.name,
                        "logo_url": team_record.logo_url or ""
                    })
        elif isinstance(state, GroupState):
            for group in state.groups:
                order = group.actual_order if group.actual_order else group.predicted_order
                for team_id in order[:2]:
                    team_obj = next((t for t in group.teams if t.team_id == team_id), None)
                    if team_obj:
                        advancing.append({
                            "id": team_obj.team_id,
                            "name": team_obj.name,
                            "logo_url": team_obj.logo_url or ""
                        })
        return advancing

    def _compute_double_elim(
        self,
        stage_id: str,
        teams: List[dict],
        stage_config: dict,
    ) -> DoubleElimState:
        collected: Dict[str, str] = {}
        matched_indices: Dict[str, tuple] = {}  # key -> (rnd_key, index)

        # Clear previous cached actual results for this stage
        for mid in list(self._actual_results.keys()):
            if mid.startswith(f"{stage_id}_"):
                del self._actual_results[mid]

        for _ in range(16):
            state = compute_double_elim_state(stage_id, teams, collected, stage_config)
            prev_size = len(collected)
            stage_results = self._results.get(stage_id, {})

            for rnd_matches in state.rounds:
                for m in rnd_matches:
                    if m.match_id in collected or not m.team1_id or not m.team2_id:
                        continue
                    found = False
                    results_list = []
                    rnd_key = f"round_{m.round_num}"
                    if isinstance(stage_results, list):
                        results_list = stage_results
                        list_key = "flat"
                    elif isinstance(stage_results, dict):
                        results_list = stage_results.get(rnd_key, [])
                        list_key = rnd_key
                    else:
                        list_key = "flat"

                    used_indices = {idx for (k, idx) in matched_indices.values() if k == list_key}

                    for idx, r in enumerate(results_list):
                        if idx in used_indices:
                            continue
                        w, lo = r.get("winner", ""), r.get("loser", "")
                        if w in (m.team1_id, m.team2_id) and lo in (m.team1_id, m.team2_id):
                            collected[m.match_id] = w
                            matched_indices[m.match_id] = (list_key, idx)
                            self._actual_results[m.match_id] = w
                            found = True
                            break
                    if not found:
                        p = self._picks.get(m.match_id, {}).get("picked")
                        if p in (m.team1_id, m.team2_id):
                            collected[m.match_id] = p

            if len(collected) == prev_size:
                break

        return compute_double_elim_state(stage_id, teams, collected, stage_config)

    def _collect_round_winners(
        self,
        stage_id: str,
        matches: List[MatchInfo],
        matched_indices: Dict[str, tuple],
    ) -> Dict[str, str]:
        """
        Build effective_winners for a list of matches.
        Real results take priority over user picks.
        """
        winners: Dict[str, str] = {}
        stage_results = self._results.get(stage_id, {})

        for m in matches:
            rnd_key = f"round_{m.round_num}"
            found_result = False
            results_list = []
            if isinstance(stage_results, list):
                results_list = stage_results
                list_key = "flat"
            elif isinstance(stage_results, dict):
                results_list = stage_results.get(rnd_key, [])
                list_key = rnd_key
            else:
                list_key = "flat"

            used_indices = {idx for (k, idx) in matched_indices.values() if k == list_key}

            for idx, r in enumerate(results_list):
                if idx in used_indices:
                    continue
                w = r.get("winner", "")
                lo = r.get("loser", "")
                if w in (m.team1_id, m.team2_id) and lo in (m.team1_id, m.team2_id):
                    winners[m.match_id] = w
                    matched_indices[m.match_id] = (list_key, idx)
                    self._actual_results[m.match_id] = w
                    found_result = True
                    break
            if not found_result:
                p = self._picks.get(m.match_id, {}).get("picked")
                if p in (m.team1_id, m.team2_id):
                    winners[m.match_id] = p

        return winners

    def _parse_round_num(self, key: Union[str, int]) -> Optional[int]:
        if isinstance(key, int):
            return key
        k = str(key).lower().strip()
        if k.startswith("round_"):
            num_part = k[6:]
            if num_part.isdigit():
                return int(num_part)
        elif k.startswith("round"):
            num_part = k[5:]
            if num_part.isdigit():
                return int(num_part)
        elif k.isdigit():
            return int(k)
        return None

    def _normalize_pair_list(self, raw_list: list) -> List[dict]:
        pairs = []
        for item in raw_list:
            if isinstance(item, dict):
                t1 = item.get("team1")
                t2 = item.get("team2")
                if not t1 or not t2:
                    if "teams" in item and isinstance(item["teams"], (list, tuple)) and len(item["teams"]) >= 2:
                        t1, t2 = item["teams"][0], item["teams"][1]
                    elif "winner" in item and "loser" in item:
                        t1, t2 = item["winner"], item["loser"]
                if t1 and t2 and t1 != t2:
                    pairs.append({
                        "team1": str(t1),
                        "team2": str(t2),
                        "match_type": item.get("match_type"),
                    })
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                pairs.append({
                    "team1": str(item[0]),
                    "team2": str(item[1]),
                })
        return pairs

    def _extract_manual_swiss_rounds(
        self, stage_id: str, stage_config: dict
    ) -> Dict[int, List[dict]]:
        manual_rounds: Dict[int, List[dict]] = {}

        # 1. Check tournament.json stage_config
        cfg_rounds = (
            stage_config.get("manual_rounds")
            or stage_config.get("rounds")
            or stage_config.get("draws")
            or stage_config.get("pairings")
            or {}
        )
        if isinstance(cfg_rounds, dict):
            for k, val in cfg_rounds.items():
                rnd_num = self._parse_round_num(k)
                if rnd_num and isinstance(val, list):
                    manual_rounds[rnd_num] = self._normalize_pair_list(val)

        # 2. Check results.json (under stage_id)
        stage_results = self._results.get(stage_id, {})
        if isinstance(stage_results, dict):
            for k, val in stage_results.items():
                rnd_num = self._parse_round_num(k)
                if rnd_num and isinstance(val, list):
                    parsed_pairs = self._normalize_pair_list(val)
                    if parsed_pairs:
                        manual_rounds[rnd_num] = parsed_pairs

        return manual_rounds

    def _compute_swiss(
        self, stage_id: str, teams: List[dict], stage_config: Optional[dict] = None
    ) -> SwissState:
        """
        Iteratively compute Swiss state.
        Each iteration discovers one more round of winners.
        Converges when no new winners are found.
        """
        # Default: LoL Swiss uses manual draw ceremonies; CS Swiss uses Buchholz.
        # Can be explicitly overridden in stage_config via manual_pairings: true/false.
        manual_pairings = (self.game == "lol")
        manual_rounds = {}
        if stage_config:
            if "manual_pairings" in stage_config:
                manual_pairings = bool(stage_config["manual_pairings"])
            elif "manual_draws" in stage_config or "manual_rounds" in stage_config:
                manual_pairings = bool(
                    stage_config.get("manual_draws") or stage_config.get("manual_rounds")
                )
            manual_rounds = self._extract_manual_swiss_rounds(stage_id, stage_config)

        collected: Dict[str, str] = {}
        matched_indices: Dict[str, tuple] = {}

        # Clear previous cached actual results for this stage
        for mid in list(self._actual_results.keys()):
            if mid.startswith(f"{stage_id}_"):
                del self._actual_results[mid]

        for _ in range(6):  # max 5 rounds + convergence check
            state = compute_swiss_state(
                stage_id, teams, collected,
                manual_pairings=manual_pairings,
                manual_rounds=manual_rounds,
            )
            prev_size = len(collected)

            for rnd_matches in state.rounds:
                new_w = self._collect_round_winners(stage_id, rnd_matches, matched_indices)
                for mid, w in new_w.items():
                    if mid not in collected:
                        collected[mid] = w

            if len(collected) == prev_size:
                break

        return compute_swiss_state(
            stage_id, teams, collected,
            manual_pairings=manual_pairings,
            manual_rounds=manual_rounds,
        )

    def _compute_bracket(self, stage_id: str, teams: List[dict]) -> BracketState:
        """Iteratively compute bracket state."""
        collected: Dict[str, str] = {}
        matched_indices: Dict[str, tuple] = {}  # key -> (rnd_key, index)

        # Clear previous cached actual results for this stage
        for mid in list(self._actual_results.keys()):
            if mid.startswith(f"{stage_id}_"):
                del self._actual_results[mid]

        for _ in range(4):  # max 3 rounds + convergence check
            state = compute_bracket_state(stage_id, teams, collected)
            prev_size = len(collected)
            stage_results = self._results.get(stage_id, {})

            for rnd_matches in state.rounds:
                for m in rnd_matches:
                    if m.match_id in collected or not m.team1_id or not m.team2_id:
                        continue
                    found = False
                    results_list = []
                    rnd_key = f"round_{m.round_num}"
                    if isinstance(stage_results, list):
                        results_list = stage_results
                        list_key = "flat"
                    elif isinstance(stage_results, dict):
                        results_list = stage_results.get(rnd_key, [])
                        list_key = rnd_key
                    else:
                        list_key = "flat"

                    used_indices = {idx for (k, idx) in matched_indices.values() if k == list_key}

                    for idx, r in enumerate(results_list):
                        if idx in used_indices:
                            continue
                        w, lo = r.get("winner", ""), r.get("loser", "")
                        if w in (m.team1_id, m.team2_id) and lo in (m.team1_id, m.team2_id):
                            collected[m.match_id] = w
                            matched_indices[m.match_id] = (list_key, idx)
                            self._actual_results[m.match_id] = w
                            found = True
                            break
                    if not found:
                        p = self._picks.get(m.match_id, {}).get("picked")
                        if p in (m.team1_id, m.team2_id):
                            collected[m.match_id] = p

            if len(collected) == prev_size:
                break

        return compute_bracket_state(stage_id, teams, collected)

    def _compute_group_stage(self, stage_id: str, stage_config: dict) -> GroupState:
        """Compute group stage state from config + picks + results."""
        groups_config = stage_config.get("groups", [])

        # Load predicted orders from picks
        predicted_orders: Dict[str, List[str]] = {}
        for gconf in groups_config:
            gid = gconf["id"]
            match_id = f"{stage_id}_{gid}_order"
            pick_data = self._picks.get(match_id, {})
            picked = pick_data.get("picked")
            if isinstance(picked, list):
                predicted_orders[gid] = picked

        # Load actual orders and third-place rankings from results.json
        actual_orders: Dict[str, List[str]] = {}
        stage_results = self._results.get(stage_id, {})
        for gconf in groups_config:
            gid = gconf["id"]
            standings = stage_results.get(gid, {}).get("final_standings", [])
            if standings:
                actual_orders[gid] = standings

        third_place_rankings: Optional[List[str]] = stage_results.get("third_place_rankings") or None

        return compute_group_state(
            stage_id, groups_config, predicted_orders, actual_orders, third_place_rankings
        )

    def _resolve_wc_teams(self, teams: List[dict]) -> List[dict]:
        """
        Resolve WC bracket slot IDs (1A, 2B, 3rd_1, etc.) to real team IDs
        from the group stage state.
        """
        # Find the groups stage
        groups_stage = next((s for s in self.stages if s["type"] == "group_stage"), None)
        if not groups_stage:
            return teams  # No resolution possible yet

        group_state: Optional[GroupState] = self.compute_stage_state(groups_stage)
        if not group_state:
            return teams

        # Build lookup: group_id → ordered team_ids (ONLY from actual locked orders)
        group_orders: Dict[str, List[str]] = {}
        for g in group_state.groups:
            if g.actual_order:
                group_orders[g.group_id] = g.actual_order

        # Map group letter to group_id
        letter_to_gid: Dict[str, str] = {}
        for g in group_state.groups:
            # group_id like "group_a" → letter "A"
            letter = g.group_id.replace("group_", "").upper()
            letter_to_gid[letter] = g.group_id

        # Find and rank third-place teams ONLY if third-place rankings are known/populated in results
        all_thirds: List[dict] = []
        if group_state.third_place_rankings_known:
            stage_results = self._results.get(groups_stage["id"], {})
            third_place_rankings = stage_results.get("third_place_rankings") or []
            
            thirds_map = {}
            for g in group_state.groups:
                if g.actual_order and len(g.actual_order) >= 3:
                    third_id = g.actual_order[2]
                    team_obj = next((t for t in g.teams if t.team_id == third_id), None)
                    if team_obj:
                        thirds_map[g.group_id] = {
                            "team_id": third_id,
                            "name": team_obj.name,
                            "logo_url": team_obj.logo_url or "",
                        }
            
            for gid in third_place_rankings:
                if gid in thirds_map:
                    all_thirds.append(thirds_map[gid])

        def _resolve_slot(slot_id: str) -> Optional[dict]:
            """Resolve a bracket slot like 1A, 2B, 3rd_1 to team info."""
            if slot_id.startswith("3rd_"):
                rank = int(slot_id[4:]) - 1  # 0-indexed
                if rank < len(all_thirds):
                    t = all_thirds[rank]
                    return {"id": t["team_id"], "name": t["name"], "logo_url": t["logo_url"]}
                return None
            if slot_id[0].isdigit():
                finish = int(slot_id[0])   # 1=winner, 2=runner-up
                letter = slot_id[1:].upper()
                gid = letter_to_gid.get(letter)
                if gid and gid in group_orders:
                    order = group_orders[gid]
                    idx = finish - 1
                    if idx < len(order):
                        tid = order[idx]
                        team_obj = next(
                            (t for g in group_state.groups for t in g.teams if t.team_id == tid),
                            None
                        )
                        if team_obj:
                            return {"id": tid, "name": team_obj.name, "logo_url": team_obj.logo_url or ""}
            return None

        resolved: List[dict] = []
        for team in teams:
            info = _resolve_slot(team["id"])
            if info:
                resolved.append({
                    "id": info["id"],
                    "name": info["name"],
                    "seed": team["seed"],
                    "logo_url": info.get("logo_url", ""),
                })
            else:
                # Keep placeholder (not yet resolved)
                resolved.append(team)
        return resolved

    def _compute_wc_bracket(
        self,
        stage_id: str,
        teams: List[dict],
    ) -> WCBracketState:
        """Iteratively compute WC bracket state."""
        collected: Dict[str, str] = {}
        matched_indices: Dict[str, tuple] = {}  # key -> (rnd_key, index)

        # Clear previous cached actual results for this stage
        for mid in list(self._actual_results.keys()):
            if mid.startswith(f"{stage_id}_"):
                del self._actual_results[mid]

        for _ in range(6):
            state = compute_wc_bracket_state(stage_id, teams, collected)
            prev_size = len(collected)
            stage_results = self._results.get(stage_id, {})

            for rnd_matches in state.rounds:
                for m in rnd_matches:
                    if m.match_id in collected or not m.team1_id or not m.team2_id:
                        continue
                    found = False
                    results_list = []
                    rnd_key = f"round_{m.round_num}"
                    if isinstance(stage_results, list):
                        results_list = stage_results
                        list_key = "flat"
                    elif isinstance(stage_results, dict):
                        results_list = stage_results.get(rnd_key, [])
                        list_key = rnd_key
                    else:
                        list_key = "flat"

                    used_indices = {idx for (k, idx) in matched_indices.values() if k == list_key}

                    for idx, r in enumerate(results_list):
                        if idx in used_indices:
                            continue
                        w, lo = r.get("winner", ""), r.get("loser", "")
                        if w in (m.team1_id, m.team2_id) and lo in (m.team1_id, m.team2_id):
                            collected[m.match_id] = w
                            matched_indices[m.match_id] = (list_key, idx)
                            self._actual_results[m.match_id] = w
                            found = True
                            break
                    if not found:
                        p = self._picks.get(m.match_id, {}).get("picked")
                        if p in (m.team1_id, m.team2_id):
                            collected[m.match_id] = p

            if len(collected) == prev_size:
                break

        return compute_wc_bracket_state(stage_id, teams, collected)

    # ── Pick management ───────────────────────────────────────────────────────

    def make_pick(self, match_id: str, team_id: str) -> bool:
        """Record a pick. Returns False if the match is locked."""
        if self.is_locked(match_id):
            return False
        self._clear_cache()
        existing = self._picks.get(match_id, {}).get("picked")
        if existing == team_id:
            # Toggle: clicking same team again clears the pick
            self._picks.pop(match_id, None)
        else:
            self._picks[match_id] = {"picked": team_id, "locked": False}
        self._save_picks()
        self.update_cache()
        self.state_changed.emit()
        return True

    def make_group_pick(self, match_id: str, order: List[str]) -> None:
        """Record a group stage pick (full predicted ordering of team IDs)."""
        if self.is_locked(match_id):
            return
        self._clear_cache()
        self._picks[match_id] = {"picked": order, "locked": False}
        self._save_picks()
        self.update_cache()
        self.state_changed.emit()

    def update_cache(self) -> None:
        """Update the class-level cached accuracy values for this tournament."""
        correct, total, _ = self.get_accuracy_stats()
        self._other_accuracy_cache[str(self.tournament_dir)] = (correct, total)

    def is_locked(self, match_id: str) -> bool:
        return self._picks.get(match_id, {}).get("locked", False)

    def get_pick(self, match_id: str) -> Optional[str]:
        return self._picks.get(match_id, {}).get("picked")

    def find_result_winner(
        self, stage_id: str, round_num: int, team1_id: str, team2_id: str, match_id: Optional[str] = None
    ) -> Optional[str]:
        """Return the actual winner from results.json, or None."""
        if match_id:
            return self._actual_results.get(match_id)

        rnd_key = f"round_{round_num}"
        teams = {team1_id, team2_id}
        stage_results = self._results.get(stage_id, {})
        results_list = []
        if isinstance(stage_results, list):
            results_list = stage_results
        elif isinstance(stage_results, dict):
            results_list = stage_results.get(rnd_key, [])

        for r in results_list:
            w, lo = r.get("winner", ""), r.get("loser", "")
            if w in teams and lo in teams:
                return w
        return None

    def _lock_picks_from_results(self) -> None:
        """Lock all picks that now have actual results."""
        for stage in self.stages:
            stage_id = stage["id"]
            # Group stage uses a different pick structure — skip match-level locking
            if stage.get("type") in ("group_stage", "gsl_groups"):
                continue
            state = self.compute_stage_state(stage)
            if state is None:
                continue
            all_matches = [m for rnd in state.rounds for m in rnd]
            for m in all_matches:
                # Skip TBD bracket slots (team IDs not yet resolved)
                if not m.team1_id or not m.team2_id:
                    continue
                actual = self.find_result_winner(
                    stage_id, m.round_num, m.team1_id, m.team2_id, m.match_id
                )
                if actual:
                    if m.match_id not in self._picks:
                        self._picks[m.match_id] = {}
                    self._picks[m.match_id]["locked"] = True
                else:
                    if m.match_id in self._picks and self._picks[m.match_id].get("locked"):
                        self._picks[m.match_id]["locked"] = False

    # ── HLTV Pick'Em ──────────────────────────────────────────────────────────

    @property
    def has_hltv_pickem(self) -> bool:
        """True for CS tournaments that have Swiss stages eligible for HLTV Pick'Em."""
        return self.game == "cs" and len(self.get_hltv_stages()) >= 1

    def get_hltv_stages(self) -> List[dict]:
        """Return up to the first 3 Swiss stages (Stage 1, Stage 2, Stage 3)."""
        return [s for s in self.stages if s.get("type") == "swiss"][:3]

    def _collect_actual_round_winners(
        self,
        stage_id: str,
        matches: List[MatchInfo],
        matched_indices: Dict[str, tuple],
    ) -> Dict[str, str]:
        """Collect ONLY real results.json winners for a list of Swiss matches."""
        winners: Dict[str, str] = {}
        stage_results = self._results.get(stage_id, {})

        for m in matches:
            rnd_key = f"round_{m.round_num}"
            results_list = []
            if isinstance(stage_results, list):
                results_list = stage_results
                list_key = "flat"
            elif isinstance(stage_results, dict):
                results_list = stage_results.get(rnd_key, [])
                list_key = rnd_key
            else:
                list_key = "flat"

            used_indices = {idx for (k, idx) in matched_indices.values() if k == list_key}
            for idx, r in enumerate(results_list):
                if idx in used_indices:
                    continue
                w = r.get("winner", "")
                lo = r.get("loser", "")
                if w in (m.team1_id, m.team2_id) and lo in (m.team1_id, m.team2_id):
                    winners[m.match_id] = w
                    matched_indices[m.match_id] = (list_key, idx)
                    break

        return winners

    def _resolve_actual_dynamic_teams(self, teams: List[dict]) -> List[dict]:
        """Resolve *_advN slots strictly from actual results.json (never user picks)."""
        resolved_teams = []
        for team in teams:
            tid = team["id"]
            if "_adv" in tid:
                parts = tid.split("_adv")
                if len(parts) == 2 and parts[1].isdigit():
                    prev_stage_id = parts[0]
                    idx = int(parts[1]) - 1
                    prev_state = self.compute_actual_swiss_state(prev_stage_id)
                    if prev_state and self.is_swiss_stage_actually_finished(prev_stage_id):
                        advancing = self._get_advancing_teams_from_state(prev_state)
                        if idx < len(advancing):
                            resolved_teams.append({
                                "id": advancing[idx]["id"],
                                "name": advancing[idx]["name"],
                                "seed": team["seed"],
                                "logo_url": advancing[idx].get("logo_url", ""),
                            })
                            continue
            resolved_teams.append(team)
        return resolved_teams

    def compute_actual_swiss_state(self, stage_id: str) -> Optional[SwissState]:
        """Compute Swiss state strictly from results.json (ignoring match picks)."""
        if stage_id in self._actual_swiss_cache:
            return self._actual_swiss_cache[stage_id]

        stage_config = next(
            (s for s in self.stages if s["id"] == stage_id and s.get("type") == "swiss"),
            None,
        )
        if not stage_config:
            return None

        resolved_teams = self._resolve_actual_dynamic_teams(stage_config.get("teams", []))

        manual_pairings = (self.game == "lol")
        if "manual_pairings" in stage_config:
            manual_pairings = bool(stage_config["manual_pairings"])
        elif "manual_draws" in stage_config or "manual_rounds" in stage_config:
            manual_pairings = bool(
                stage_config.get("manual_draws") or stage_config.get("manual_rounds")
            )
        manual_rounds = self._extract_manual_swiss_rounds(stage_id, stage_config)

        collected: Dict[str, str] = {}
        matched_indices: Dict[str, tuple] = {}

        for _ in range(6):
            state = compute_swiss_state(
                stage_id, resolved_teams, collected,
                manual_pairings=manual_pairings,
                manual_rounds=manual_rounds,
            )
            prev_size = len(collected)
            for rnd_matches in state.rounds:
                new_w = self._collect_actual_round_winners(stage_id, rnd_matches, matched_indices)
                for mid, w in new_w.items():
                    if mid not in collected:
                        collected[mid] = w
            if len(collected) == prev_size:
                break

        final_state = compute_swiss_state(
            stage_id, resolved_teams, collected,
            manual_pairings=manual_pairings,
            manual_rounds=manual_rounds,
        )
        self._actual_swiss_cache[stage_id] = final_state
        return final_state

    def is_swiss_stage_actually_finished(self, stage_id: str) -> bool:
        """True iff all teams in the Swiss stage have finished (advanced or eliminated) in results.json."""
        state = self.compute_actual_swiss_state(stage_id)
        if not state or not state.teams:
            return False
        if any(is_placeholder_team_id(tid) for tid in state.teams):
            return False
        return all(t.status != "active" for t in state.teams.values())

    def has_round1_results(self, stage_id: str) -> bool:
        """True if results.json already contains at least one Round 1 result for stage_id."""
        stage_results = self._results.get(stage_id)
        if isinstance(stage_results, dict):
            r1 = stage_results.get("round_1")
            return isinstance(r1, list) and len(r1) > 0
        if isinstance(stage_results, list):
            return len(stage_results) > 0
        return False

    def is_hltv_stage_locked(self, stage_id: str) -> bool:
        """HLTV picks lock once Round 1 results appear for that stage."""
        return self.has_round1_results(stage_id)

    def get_hltv_stage_teams(self, stage_id: str) -> List[Optional[dict]]:
        """
        Return the 16-slot team pool for an HLTV sub-stage.

        Rules:
          - Stage 2 & Stage 3 remain completely empty ([None] * 16) until the
            preceding Swiss stage has fully finished in results.json.
          - Any unresolved placeholder team ID (e.g. "stage2_seed1", "stage1_adv1")
            is returned as None so the UI renders an empty tile.
        """
        hltv_stages = self.get_hltv_stages()
        stage_idx = next((i for i, s in enumerate(hltv_stages) if s["id"] == stage_id), None)
        if stage_idx is None:
            return [None] * 16

        if stage_idx > 0:
            prev_stage_id = hltv_stages[stage_idx - 1]["id"]
            if not self.is_swiss_stage_actually_finished(prev_stage_id):
                return [None] * 16

        stage_config = hltv_stages[stage_idx]
        resolved = self._resolve_actual_dynamic_teams(stage_config.get("teams", []))
        pool: List[Optional[dict]] = []
        for team in resolved[:16]:
            if is_placeholder_team_id(team.get("id")):
                pool.append(None)
            else:
                pool.append(team)
        while len(pool) < 16:
            pool.append(None)
        return pool

    def get_hltv_picks(self, stage_id: str) -> Dict[str, List[Optional[str]]]:
        """Return normalized HLTV picks dict for stage_id."""
        hltv_root = self._picks.get("hltv", {})
        raw = hltv_root.get(stage_id) if isinstance(hltv_root, dict) else None
        return normalize_hltv_stage_picks(raw)

    def _save_hltv_stage_picks(
        self, stage_id: str, picks: Dict[str, List[Optional[str]]]
    ) -> None:
        if not isinstance(self._picks.get("hltv"), dict):
            self._picks["hltv"] = {}
        self._picks["hltv"][stage_id] = picks
        self._save_picks()
        self.update_cache()
        self.state_changed.emit()

    def set_hltv_slot(
        self, stage_id: str, category: str, slot_idx: int, team_id: Optional[str]
    ) -> bool:
        """Assign (or clear with None) a team in a specific HLTV slot."""
        if self.is_hltv_stage_locked(stage_id):
            return False
        if category not in HLTV_SLOT_COUNTS:
            return False
        if slot_idx < 0 or slot_idx >= HLTV_SLOT_COUNTS[category]:
            return False

        picks = self.get_hltv_picks(stage_id)
        if team_id:
            # Remove team_id from any existing slot in this stage (move semantics)
            for cat in HLTV_CATEGORIES:
                for i, tid in enumerate(picks[cat]):
                    if tid == team_id:
                        picks[cat][i] = None
        picks[category][slot_idx] = team_id
        self._save_hltv_stage_picks(stage_id, picks)
        return True

    def swap_hltv_slots(
        self,
        stage_id: str,
        src_cat: str,
        src_idx: int,
        dst_cat: str,
        dst_idx: int,
    ) -> bool:
        """Move or swap teams between two HLTV slots within the same stage."""
        if self.is_hltv_stage_locked(stage_id):
            return False
        if src_cat not in HLTV_SLOT_COUNTS or dst_cat not in HLTV_SLOT_COUNTS:
            return False
        if not (0 <= src_idx < HLTV_SLOT_COUNTS[src_cat]):
            return False
        if not (0 <= dst_idx < HLTV_SLOT_COUNTS[dst_cat]):
            return False
        if src_cat == dst_cat and src_idx == dst_idx:
            return False

        picks = self.get_hltv_picks(stage_id)
        picks[src_cat][src_idx], picks[dst_cat][dst_idx] = (
            picks[dst_cat][dst_idx],
            picks[src_cat][src_idx],
        )
        self._save_hltv_stage_picks(stage_id, picks)
        return True

    def clear_hltv_stage(self, stage_id: str) -> bool:
        """Clear all 10 HLTV slots for stage_id."""
        if self.is_hltv_stage_locked(stage_id):
            return False
        self._save_hltv_stage_picks(stage_id, empty_hltv_stage_picks())
        return True

    def get_hltv_stage_score(self, stage_id: str) -> Tuple[int, int]:
        """Return (correct, decided_total) for one HLTV sub-stage (max 10)."""
        actual_state = self.compute_actual_swiss_state(stage_id)
        actual_teams = actual_state.teams if actual_state else {}
        return score_hltv_stage(self.get_hltv_picks(stage_id), actual_teams)

    def get_hltv_accuracy_stats(self) -> Tuple[int, int, float]:
        """Return combined (correct, decided_total, pct) across all HLTV stages (max 30)."""
        if not self.has_hltv_pickem:
            return 0, 0, 0.0
        total_correct = 0
        total_decided = 0
        for stage in self.get_hltv_stages():
            c, t = self.get_hltv_stage_score(stage["id"])
            total_correct += c
            total_decided += t
        pct = (total_correct / total_decided * 100.0) if total_decided else 0.0
        return total_correct, total_decided, pct

    # ── Accuracy ──────────────────────────────────────────────────────────────

    def get_accuracy_stats(self, stage_id: Optional[str] = None) -> Tuple[int, int, float]:
        """Returns (correct, total, percentage) for a single stage (if stage_id provided) or overall."""
        if stage_id == "hltv":
            return self.get_hltv_accuracy_stats()

        correct_sum = 0.0
        total_sum = 0.0
        for stage in self.stages:
            current_stage_id = stage["id"]
            if stage_id is not None and current_stage_id != stage_id:
                continue
            state = self.compute_stage_state(stage)
            if state is None:
                continue

            if isinstance(state, GroupState):
                stage_type = stage.get("type")
                if stage_type == "gsl_groups":
                    for group in state.groups:
                        earned, max_pts = score_gsl_group_picks(group)
                        if max_pts > 0:
                            total_sum += max_pts
                            correct_sum += earned
                else:
                    # Hybrid group scoring: max 1.0 per group
                    for group in state.groups:
                        earned, max_pts = score_group_picks(group)
                        if max_pts > 0:
                            # Scale to integer-friendly counts (multiply by 8 so 1.0 = 8 pts)
                            total_sum += 8.0
                            correct_sum += earned * 8.0
            else:
                all_matches = [m for rnd in state.rounds for m in rnd]
                for m in all_matches:
                    actual = self.find_result_winner(
                        current_stage_id, m.round_num, m.team1_id, m.team2_id, m.match_id
                    )
                    picked = self.get_pick(m.match_id)
                    if actual and picked:
                        total_sum += 1
                        if picked == actual:
                            correct_sum += 1

        # Include HLTV Pick'Em points in overall tournament accuracy
        if stage_id is None and self.has_hltv_pickem:
            hltv_c, hltv_t, _ = self.get_hltv_accuracy_stats()
            correct_sum += hltv_c
            total_sum += hltv_t

        correct = int(round(correct_sum))
        total = int(round(total_sum))
        pct = (correct_sum / total_sum * 100) if total_sum else 0.0
        return correct, total, pct

    def get_game_accuracy_stats(self) -> Tuple[int, int, float]:
        """Returns (correct, total, percentage) across all tournaments of the same game."""
        correct = 0
        total = 0

        # Include current tournament
        cur_correct, cur_total = self._other_accuracy_cache.get(str(self.tournament_dir), (0, 0))
        if cur_total == 0:
            cur_correct, cur_total, _ = self.get_accuracy_stats()
        correct += cur_correct
        total += cur_total

        # Scan for other tournaments of the same game
        parent_dir = self.tournament_dir.parent
        if parent_dir.exists():
            for d in parent_dir.iterdir():
                if d.is_dir() and d != self.tournament_dir:
                    t_json = d / "tournament.json"
                    if t_json.exists():
                        d_str = str(d)
                        if d_str in self._other_accuracy_cache:
                            o_correct, o_total = self._other_accuracy_cache[d_str]
                            correct += o_correct
                            total += o_total
                        else:
                            try:
                                with open(t_json, encoding="utf-8") as f:
                                    data = json.load(f)
                                if data.get("game", "cs") == self.game:
                                    # Instantiate a temporary non-watching manager
                                    other_mgr = TournamentManager(str(d), str(self.saves_dir), watch=False)
                                    o_correct, o_total = self._other_accuracy_cache.get(d_str, (0, 0))
                                    correct += o_correct
                                    total += o_total
                                    other_mgr.deleteLater()
                            except Exception:
                                pass

        pct = (correct / total * 100) if total else 0.0
        return correct, total, pct

    def get_all_games_accuracy_stats(self) -> Tuple[int, int, float]:
        """Returns (correct, total, percentage) across all tournaments of all games."""
        correct = 0
        total = 0

        # Include current tournament
        cur_correct, cur_total = self._other_accuracy_cache.get(str(self.tournament_dir), (0, 0))
        if cur_total == 0:
            cur_correct, cur_total, _ = self.get_accuracy_stats()
        correct += cur_correct
        total += cur_total

        # Scan for all other tournaments
        parent_dir = self.tournament_dir.parent
        if parent_dir.exists():
            for d in parent_dir.iterdir():
                if d.is_dir() and d != self.tournament_dir:
                    t_json = d / "tournament.json"
                    if t_json.exists():
                        d_str = str(d)
                        if d_str in self._other_accuracy_cache:
                            o_correct, o_total = self._other_accuracy_cache[d_str]
                            correct += o_correct
                            total += o_total
                        else:
                            try:
                                # Instantiate a temporary non-watching manager
                                other_mgr = TournamentManager(str(d), str(self.saves_dir), watch=False)
                                o_correct, o_total = self._other_accuracy_cache.get(d_str, (0, 0))
                                correct += o_correct
                                total += o_total
                                other_mgr.deleteLater()
                            except Exception:
                                pass

        pct = (correct / total * 100) if total else 0.0
        return correct, total, pct

    # ── Logo caching ──────────────────────────────────────────────────────────

    def ensure_logo_cached(
        self, team_id: str, logo_url: str, cache_dir: Path
    ) -> Optional[str]:
        """
        Download and cache a team logo if not already present.
        Returns the local file path, or None on failure.
        """
        import urllib.request

        cache_dir.mkdir(parents=True, exist_ok=True)
        ext = ".svg" if ".svg" in logo_url else ".png"
        cached = cache_dir / f"{team_id}{ext}"

        if cached.exists():
            return str(cached)

        try:
            req = urllib.request.Request(
                logo_url,
                headers={
                    "User-Agent": "PickemsLogoFetcher/1.0 (mchang@users.noreply.github.com)",
                    "Accept-Encoding": "gzip",
                },
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = resp.read()
                if resp.info().get('Content-Encoding') == 'gzip':
                    import gzip
                    data = gzip.decompress(data)
            with open(cached, "wb") as f:
                f.write(data)
            return str(cached)
        except Exception:
            return None

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def tournament_name(self) -> str:
        return self._tournament.get("name", "Unknown Tournament")

    @property
    def tournament_id(self) -> str:
        return self._tournament.get("id", "unknown")

    @property
    def game(self) -> str:
        return self._tournament.get("game", "cs")

    @property
    def stages(self) -> List[dict]:
        return self._tournament.get("stages", [])
