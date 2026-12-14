"""
Edit existing Garmin Connect workouts in place.

Garmin's workout service accepts a PUT of the whole workout to
/workout-service/workout/{id}. The workout keeps its id, so calendar
entries that point at it stay scheduled. Kept in its own module so the
fork's upstream syncs touch as little shared code as possible.
"""
import json
from typing import Any, Dict, Literal

from garmin_mcp import workout_builders
from garmin_mcp.workouts import (
    _normalize_workout_steps,
    _validate_end_condition_steps,
    _validate_target_type_steps,
)

# The garmin_client will be set by the main file
garmin_client = None


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _build_with(builder: str, params: Dict[str, Any]) -> dict:
    """Build workout JSON with the same builder the matching create_* tool uses."""
    if builder == "swim":
        from garmin_mcp.swimming import build_swim_json
        return build_swim_json(**params)
    builders = {
        "run": workout_builders.build_run_json,
        "run_interval": workout_builders.build_run_interval_json,
        "walk_run": workout_builders.build_walk_run_json,
        "z2_walk": workout_builders.build_z2_walk_json,
        "strength": workout_builders.build_strength_json,
    }
    if builder not in builders:
        raise ValueError(
            f"Unknown builder {builder!r}; use one of: {', '.join([*builders, 'swim'])}"
        )
    return builders[builder](**params)


def _put_workout(workout_id: int, changes: dict) -> str:
    """Overlay changes on the stored workout and PUT it back under the same id."""
    _normalize_workout_steps(changes)
    _validate_end_condition_steps(changes)
    _validate_target_type_steps(changes)

    current = garmin_client.get_workout_by_id(workout_id)
    if not current:
        return json.dumps({
            "status": "failed",
            "workout_id": workout_id,
            "message": f"Workout {workout_id} not found",
        }, indent=2)

    # Start from the stored workout so server-side fields (ownerId, author,
    # dates, pool settings, ...) survive; the given fields replace theirs.
    payload = {**current, **changes, "workoutId": current.get("workoutId", workout_id)}

    url = f"workout-service/workout/{workout_id}"
    response = garmin_client.client.put("connectapi", url, json=payload)
    status_code = getattr(response, "status_code", None)
    if status_code in (200, 204):
        return json.dumps({
            "status": "success",
            "workout_id": workout_id,
            "name": payload.get("workoutName"),
            "message": f"Workout {workout_id} updated in place; its schedule is kept",
        }, indent=2)
    return json.dumps({
        "status": "failed",
        "workout_id": workout_id,
        "http_status": status_code,
        "message": f"Failed to update workout: HTTP {status_code}",
    }, indent=2)


def register_tools(app):
    """Register workout editing tools with the MCP server app"""

    @app.tool()
    async def update_workout(workout_id: int, workout_data: dict) -> str:
        """Edit an existing workout in place (any sport type)

        Replaces fields of the stored workout and saves it under the same
        workout id, so every calendar entry that schedules it is kept.
        Prefer this over delete + upload, which loses the schedule.

        workout_data uses the same structure and rules as upload_workout.
        Only the top-level fields you pass are replaced; the rest are kept
        from the stored workout. So {"workoutName": "New name"} only renames,
        and passing "workoutSegments" replaces all steps. To change one step,
        read the workout with get_workout_by_id(raw=True), edit its
        workoutSegments and pass them back.

        Args:
            workout_id: Id of the workout to edit (from get_workouts)
            workout_data: Workout fields to replace, as in upload_workout
        """
        try:
            return _put_workout(workout_id, dict(workout_data))
        except Exception as e:
            return json.dumps({
                "status": "failed",
                "workout_id": workout_id,
                "message": f"Failed to update workout: {str(e)}",
            }, indent=2)

    @app.tool()
    async def update_workout_with_builder(
        workout_id: int,
        builder: Literal["run", "run_interval", "walk_run", "z2_walk", "strength", "swim"],
        params: Dict[str, Any],
    ) -> str:
        """Rebuild an existing workout in place with a create_* builder

        Builds the workout exactly like the matching create tool, then saves
        it over the existing workout under the same id, so its calendar
        entries are kept. Name, description, sport and all steps are replaced.

        builder -> tool whose arguments go in params:
        - "run" -> create_run_workout
        - "run_interval" -> create_run_interval_workout
        - "walk_run" -> create_walk_run_workout
        - "z2_walk" -> create_z2_walk_workout
        - "strength" -> create_strength_workout
        - "swim" -> create_swim_workout

        Example: builder="run", params={"name": "Easy 40", "run_seconds": 2400,
        "warmup_min": 5, "cooldown_min": 5, "hr_zone": "Z2"}

        Args:
            workout_id: Id of the workout to edit (from get_workouts)
            builder: Which create_* builder to use
            params: Arguments of that create_* tool
        """
        try:
            return _put_workout(workout_id, _build_with(builder, dict(params)))
        except Exception as e:
            return json.dumps({
                "status": "failed",
                "workout_id": workout_id,
                "message": f"Failed to update workout: {str(e)}",
            }, indent=2)

    return app
