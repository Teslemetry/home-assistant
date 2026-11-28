"""Test the Tesla Fleet button platform."""

from collections.abc import Generator
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric import ec
import pytest
from pytest_homeassistant.common import MockConfigEntry
from syrupy.assertion import SnapshotAssertion
from tesla_fleet_api.exceptions import NotOnWhitelistFault

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, ButtonService
from homeassistant.const import Platform, TargetKey
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from . import assert_entities, setup_platform
from .const import COMMAND_OK, VEHICLE_ASLEEP, VEHICLE_DATA


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_button(
    hass: HomeAssistant,
    snapshot: SnapshotAssertion,
    normal_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Tests that the button entities are correct."""

    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])
    assert_entities(hass, normal_config_entry.entry_id, entity_registry, snapshot)

    await hass.services.async_call(
        BUTTON_DOMAIN,
        ButtonService.PRESS,
        {TargetKey.ENTITY_ID: ["button.test_wake"]},
        blocking=True,
    )


@pytest.mark.parametrize(
    ("name", "func"),
    [
        ("flash_lights", "flash_lights"),
        ("honk_horn", "honk_horn"),
        ("keyless_driving", "remote_start_drive"),
        ("play_fart", "remote_boombox"),
        ("homelink", "trigger_homelink"),
    ],
)
async def test_press(
    hass: HomeAssistant, normal_config_entry: MockConfigEntry, name: str, func: str
) -> None:
    """Test pressing the API buttons."""
    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    with patch(
        f"tesla_fleet_api.tesla.VehicleFleet.{func}",
        return_value=COMMAND_OK,
    ) as command:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {TargetKey.ENTITY_ID: [f"button.test_{name}"]},
            blocking=True,
        )
        command.assert_called_once()


async def test_homelink_no_location(
    hass: HomeAssistant, normal_config_entry: MockConfigEntry
) -> None:
    """Test pressing homelink without vehicle location raises a translated error."""
    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    coordinator = normal_config_entry.runtime_data.vehicles[0].coordinator
    coordinator.data.pop("drive_state_latitude", None)
    coordinator.data.pop("drive_state_longitude", None)

    with (
        patch("tesla_fleet_api.tesla.VehicleFleet.trigger_homelink") as command,
        pytest.raises(HomeAssistantError) as error,
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {TargetKey.ENTITY_ID: ["button.test_homelink"]},
            blocking=True,
        )
    assert error.value.translation_key == "homelink_no_location"
    command.assert_not_called()


async def test_press_signing_error(
    hass: HomeAssistant, normal_config_entry: MockConfigEntry, mock_products: AsyncMock
) -> None:
    """Test pressing a button with a signing error."""
    # Enable Signing
    new_product = deepcopy(mock_products.return_value)
    new_product["response"][0]["command_signing"] = "required"
    mock_products.return_value = new_product

    with (
        patch("homeassistant.components.tesla_fleet.TeslaFleetApi.get_private_key"),
    ):
        await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    with (
        patch("homeassistant.components.tesla_fleet.TeslaFleetApi.get_private_key"),
        patch(
            "tesla_fleet_api.tesla.VehicleSigned.flash_lights",
            side_effect=NotOnWhitelistFault,
        ),
        pytest.raises(HomeAssistantError) as error,
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {TargetKey.ENTITY_ID: ["button.test_flash_lights"]},
            blocking=True,
        )
    assert error.from_exception(NotOnWhitelistFault)


@pytest.fixture
def signing_vehicle(mock_products: AsyncMock) -> Generator[None]:
    """Make the vehicle require command signing."""
    products = deepcopy(mock_products.return_value)
    products["response"][0]["command_signing"] = "required"
    mock_products.return_value = products
    with patch(
        "homeassistant.components.tesla_fleet.TeslaFleetApi.private_key",
        ec.generate_private_key(ec.SECP256R1()),
    ):
        yield


def set_firmware(mock_vehicle_data: AsyncMock, firmware: str) -> None:
    """Set the firmware the vehicle reports in vehicle_data."""
    vehicle_data = deepcopy(VEHICLE_DATA)
    vehicle_data["response"]["vehicle_state"]["car_version"] = firmware
    mock_vehicle_data.return_value = vehicle_data


@pytest.mark.usefixtures("signing_vehicle")
@pytest.mark.parametrize(
    ("firmware", "expected"),
    [
        pytest.param("2026.40.1 06f534d46010", False, id="below_threshold"),
        pytest.param("2026.44.0 06f534d46010", True, id="at_threshold"),
    ],
)
async def test_battery_preconditioning_firmware_gate(
    hass: HomeAssistant,
    normal_config_entry: MockConfigEntry,
    mock_vehicle_data: AsyncMock,
    firmware: str,
    expected: bool,
) -> None:
    """Tests that battery preconditioning buttons require firmware >= 2026.44."""
    set_firmware(mock_vehicle_data, firmware)

    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    # An ungated button proves setup ran, so a missing gated button is the gate.
    assert hass.states.get("button.test_wake") is not None
    assert (
        hass.states.get("button.test_start_battery_preconditioning") is not None
    ) == expected
    assert (
        hass.states.get("button.test_stop_battery_preconditioning") is not None
    ) == expected


@pytest.mark.usefixtures("signing_vehicle")
async def test_battery_preconditioning_asleep_at_setup(
    hass: HomeAssistant,
    normal_config_entry: MockConfigEntry,
    mock_vehicle_state: AsyncMock,
) -> None:
    """Tests that a vehicle asleep at setup, with unknown firmware, gets the buttons."""
    mock_vehicle_state.return_value = VEHICLE_ASLEEP

    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    assert hass.states.get("button.test_start_battery_preconditioning") is not None
    assert hass.states.get("button.test_stop_battery_preconditioning") is not None


async def test_battery_preconditioning_requires_signing(
    hass: HomeAssistant,
    normal_config_entry: MockConfigEntry,
    mock_vehicle_data: AsyncMock,
) -> None:
    """Tests that battery preconditioning buttons need a signing vehicle."""
    set_firmware(mock_vehicle_data, "2026.44.0 06f534d46010")

    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    assert hass.states.get("button.test_wake") is not None
    assert hass.states.get("button.test_start_battery_preconditioning") is None
    assert hass.states.get("button.test_stop_battery_preconditioning") is None


@pytest.mark.usefixtures("signing_vehicle")
@pytest.mark.parametrize(
    ("name", "func"),
    [
        ("start_battery_preconditioning", "manual_preconditioning_start"),
        ("stop_battery_preconditioning", "manual_preconditioning_stop"),
    ],
)
async def test_press_battery_preconditioning(
    hass: HomeAssistant,
    normal_config_entry: MockConfigEntry,
    mock_vehicle_data: AsyncMock,
    name: str,
    func: str,
) -> None:
    """Test pressing the battery preconditioning buttons."""
    set_firmware(mock_vehicle_data, "2026.44.0 06f534d46010")

    await setup_platform(hass, normal_config_entry, [Platform.BUTTON])

    with patch(
        f"tesla_fleet_api.tesla.VehicleSigned.{func}",
        return_value=COMMAND_OK,
    ) as command:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {TargetKey.ENTITY_ID: [f"button.test_{name}"]},
            blocking=True,
        )
        command.assert_called_once_with()
