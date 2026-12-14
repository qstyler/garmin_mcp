"""
Integration tests for in-place workout editing (workout_update.py).
"""
import json
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from garmin_mcp import workout_update

STORED = {
    "workoutId": 555,
    "ownerId": 80653452,
    "workoutName": "Old name",
    "description": "old",
    "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
    "workoutSegments": [{"segmentOrder": 1, "workoutSteps": []}],
    "createdDate": "2024-01-10T08:00:00.0",
}


@pytest.fixture
def app_with_update(mock_garmin_client):
    workout_update.configure(mock_garmin_client)
    mock_garmin_client.get_workout_by_id.return_value = dict(STORED)
    mock_garmin_client.client.put.return_value = Mock(status_code=204)
    app = FastMCP("Test Workout Update")
    return workout_update.register_tools(app)


async def _call(app, name, args):
    result = await app.call_tool(name, args)
    return json.loads(result[0][0].text)


@pytest.mark.asyncio
async def test_update_workout_renames_and_keeps_stored_fields(app_with_update, mock_garmin_client):
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutName": "New name"}})

    assert data["status"] == "success"
    args, kwargs = mock_garmin_client.client.put.call_args
    assert args == ("connectapi", "workout-service/workout/555")
    assert kwargs["json"] == {**STORED, "workoutName": "New name"}
    mock_garmin_client.upload_workout.assert_not_called()
    mock_garmin_client.delete_workout.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_normalizes_steps(app_with_update, mock_garmin_client):
    segments = [{
        "segmentOrder": 1,
        "sportType": {"sportTypeId": 2, "sportTypeKey": "cycling"},
        "workoutSteps": [{
            "type": "ExecutableStepDTO",
            "stepOrder": 1,
            "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
            "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
            "endConditionValue": 600.0,
            "targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone"},
            "targetValueOne": 2,
        }],
    }]
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutSegments": segments}})

    assert data["status"] == "success"
    step = mock_garmin_client.client.put.call_args.kwargs["json"]["workoutSegments"][0]["workoutSteps"][0]
    assert step["zoneNumber"] == 2
    assert step.get("targetValueOne") is None


@pytest.mark.asyncio
async def test_update_workout_rejects_bad_target_before_put(app_with_update, mock_garmin_client):
    segments = [{"segmentOrder": 1, "workoutSteps": [{
        "type": "ExecutableStepDTO",
        "stepOrder": 1,
        "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
        "endConditionValue": 600.0,
        "targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "pace.zone"},
    }]}]
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutSegments": segments}})

    assert data["status"] == "failed"
    mock_garmin_client.client.put.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_not_found(app_with_update, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = None
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutName": "x"}})

    assert data["status"] == "failed"
    mock_garmin_client.client.put.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_http_error(app_with_update, mock_garmin_client):
    mock_garmin_client.client.put.return_value = Mock(status_code=400)
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutName": "x"}})

    assert data["status"] == "failed"
    assert data["http_status"] == 400


@pytest.mark.asyncio
async def test_update_workout_exception(app_with_update, mock_garmin_client):
    mock_garmin_client.client.put.side_effect = Exception("API Error")
    data = await _call(app_with_update, "update_workout",
                       {"workout_id": 555, "workout_data": {"workoutName": "x"}})

    assert data["status"] == "failed"
    assert "API Error" in data["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("builder,params,sport", [
    ("run", {"name": "Easy", "run_seconds": 1800, "warmup_min": 5, "cooldown_min": 5}, "running"),
    ("run_interval", {"name": "Int", "repeats": 3, "rep_seconds": 300, "recovery_seconds": 120,
                      "warmup_min": 10, "cooldown_min": 5}, "running"),
    ("walk_run", {"name": "WR", "run_seconds": 60, "walk_seconds": 60, "repeats": 5,
                  "warmup_min": 5, "cooldown_min": 5}, "running"),
    ("z2_walk", {"name": "Walk", "duration_min": 40, "hr_min": 110, "hr_max": 130}, "walking"),
    ("strength", {"name": "Gym", "exercises": [{"name": "Squat", "sets": 3, "reps": 8,
                                                "rest_seconds": 60}]}, "strength_training"),
    ("swim", {"name": "Pool", "steps": [{
        "type": "ExecutableStepDTO",
        "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
        "endCondition": {"conditionTypeId": 3, "conditionTypeKey": "distance"},
        "endConditionValue": 400,
    }]}, "swimming"),
])
async def test_update_workout_with_builder(app_with_update, mock_garmin_client, builder, params, sport):
    data = await _call(app_with_update, "update_workout_with_builder",
                       {"workout_id": 555, "builder": builder, "params": params})

    assert data["status"] == "success", data
    payload = mock_garmin_client.client.put.call_args.kwargs["json"]
    assert payload["workoutId"] == 555
    assert payload["ownerId"] == 80653452
    assert payload["workoutName"] == params["name"]
    assert payload["sportType"]["sportTypeKey"] == sport
    mock_garmin_client.upload_workout.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_with_builder_bad_params(app_with_update, mock_garmin_client):
    data = await _call(app_with_update, "update_workout_with_builder",
                       {"workout_id": 555, "builder": "run", "params": {"name": "x"}})

    assert data["status"] == "failed"
    mock_garmin_client.client.put.assert_not_called()
