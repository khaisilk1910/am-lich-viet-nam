"""The Vietnamese Lunar Calendar integration."""

from __future__ import annotations

from datetime import date
import time
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    CoreState, EVENT_HOMEASSISTANT_STARTED, HomeAssistant,
    ServiceCall, ServiceResponse, SupportsResponse, callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .amlich_core import (
    NGAY_THONG_TIN,
    THU,
    get_can_chi_day_month_year,
    get_gio_hac_dao,
    get_gio_hoang_dao,
    get_huong_xuat_hanh,
    get_lunar_date,
    get_lunar_leap_info,
    get_month_name,
    get_nhi_thap_bat_tu,
    get_thap_nhi_truc,
    get_tiet_khi,
    get_year_can_chi,
    lunar_to_solar_extended,
)
from .const import DOMAIN, VERSION

_LOGGER = logging.getLogger(__name__)

UI_URL_ROOT = "/am_lich_viet_nam_ui"
UI_DIR_PATH = "frontend"
PLATFORMS: list[Platform] = [Platform.SENSOR]

# One Lovelace resource loads all four custom cards and their visual editors.
# It is registered AFTER Home Assistant starts, never on the startup critical path.
FRONTEND_ENTRYPOINT = "am-lich-viet-nam-cards.js"
FRONTEND_MODULES = (
    "lich-block-am-duong-viet-nam.js",
    "su-kien-am-lich-card.js",
    "lich-block-am-duong-viet-nam-bubble.js",
    "lich-tuan-am-duong-viet-nam.js",
)


SERVICE_CONVERT_SCHEMA = vol.Schema(
    {
        vol.Required("conversion_type"): vol.In(
            ["solar_to_lunar", "lunar_to_solar"]
        ),
        vol.Required("day"): vol.All(cv.positive_int, vol.Range(min=1, max=31)),
        vol.Required("month"): vol.All(cv.positive_int, vol.Range(min=1, max=12)),
        vol.Required("year"): vol.All(
            cv.positive_int, vol.Range(min=1800, max=2199)
        ),
    }
)


def _check_frontend_files(frontend_path: str) -> list[str]:
    """Perform file-system inspection in a thread, not the event loop."""
    base = Path(frontend_path)
    required = (
        FRONTEND_ENTRYPOINT,
        *FRONTEND_MODULES,
        "lich-am-duong-viet-nam-core.js",
        "lich-block-am-duong-viet-nam-data.js",
        "lich-block-am-duong-viet-nam-bubble-data.js",
        "lich-block-am-duong-viet-nam-popup.js",
        *(f"assets/zodiac/{name}.webp" for name in (
            "ty", "suu", "dan", "mao", "thin", "tysnake",
            "ngo", "mui", "than", "dau", "tuat", "hoi",
        )),
    )
    return [name for name in required if not (base / name).is_file()]


def _is_duplicate_static_path_error(err: Exception) -> bool:
    """Ignore only known duplicate-route errors on integration reloads."""
    msg = str(err).lower()
    return any(token in msg for token in (
        "already registered", "already exists", "added route will never be executed",
        "duplicate",
    ))


def _own_lovelace_resource(url: str) -> bool:
    """Only match resource URLs belonging to this integration.

    Never touch other add-ons' resources or user files.
    """
    if not url.startswith(f"{UI_URL_ROOT}/"):
        return False
    path = url.split("?", 1)[0].rsplit("/", 1)[-1]
    return path in (FRONTEND_ENTRYPOINT, *FRONTEND_MODULES)


async def _async_add_lovelace_resource(hass: HomeAssistant, resource_url: str) -> str:
    """Upsert a module into Lovelace storage, preserving other resources.

    Always call async_get_info BEFORE async_items: older HA versions lazy-load
    Lovelace storage, and reading an unloaded collection can lose user data.
    """
    lovelace = hass.data.get("lovelace")
    if lovelace is None:
        raise RuntimeError("Lovelace chưa được khởi tạo")

    if lovelace.resource_mode == "yaml":
        # Resource storage is explicitly read-only in YAML mode. The single
        # compatibility script is a fallback; never overwrite YAML resources.
        from homeassistant.components.frontend import add_extra_js_url
        add_extra_js_url(hass, resource_url)
        _LOGGER.warning(
            "[Frontend] Lovelace resource_mode=yaml: dùng một module "
            "tương thích %s; để quản lý resource chuẩn, hãy thêm URL vào "
            "lovelace.resources trong configuration.yaml hoặc bật storage mode.",
            resource_url,
        )
        return "yaml-extra-js-fallback"

    collection = lovelace.resources
    # Do not remove this await. It is essential for safe lazy-load on older HA.
    await collection.async_get_info()
    items = list(collection.async_items())
    our_items = [
        item for item in items
        if _own_lovelace_resource(str(item.get("url", "")))
    ]
    current = next((item for item in our_items if item.get("url") == resource_url), None)

    if current is not None:
        if current.get("type") != "module":
            await collection.async_update_item(current["id"], {"res_type": "module"})
        chosen_id = current["id"]
        action = "unchanged"
    elif our_items:
        # Reuse the old ID to avoid accumulating one resource per update.
        prior = our_items[0]
        chosen_id = prior["id"]
        await collection.async_update_item(
            chosen_id, {"url": resource_url, "res_type": "module"}
        )
        action = "updated"
    else:
        item = await collection.async_create_item(
            {"url": resource_url, "res_type": "module"}
        )
        chosen_id = item["id"]
        action = "created"

    # Clean up duplicate old resources belonging to previous releases only.
    for stale in our_items:
        if stale["id"] != chosen_id:
            await collection.async_delete_item(stale["id"])

    _LOGGER.info(
        "[Frontend] Lovelace module %s: %s; đã dọn %s resource trùng/cũ",
        action, resource_url, len(our_items) - (1 if our_items else 0),
    )
    return f"storage-{action}"


async def _async_register_frontend_resources(hass: HomeAssistant) -> None:
    """Initialize static path and Lovelace resource outside HA startup.

    Exceptions are contained and exposed through downloadable diagnostics.
    """
    data = hass.data.setdefault(DOMAIN, {})
    if data.get("frontend_resources_registered"):
        return

    t0 = time.monotonic()
    data["frontend_state"] = "registering"
    data["frontend_error"] = None
    base_url = f"{UI_URL_ROOT}/{VERSION}"
    resource_url = f"{base_url}/{FRONTEND_ENTRYPOINT}"
    data["frontend_version_base"] = base_url
    data["frontend_resource_urls"] = (resource_url,)
    path = hass.config.path("custom_components", DOMAIN, UI_DIR_PATH)

    try:
        missing = await hass.async_add_executor_job(_check_frontend_files, path)
        if missing:
            raise FileNotFoundError(f"Thiếu file frontend: {', '.join(missing)}")
        try:
            await hass.http.async_register_static_paths(
                [StaticPathConfig(base_url, path, True)]
            )
        except (RuntimeError, ValueError) as err:
            if not _is_duplicate_static_path_error(err):
                raise
            _LOGGER.debug("[Frontend] Static path đã đăng ký: %s", base_url)
        data["frontend_http_ready"] = True

        mode = await _async_add_lovelace_resource(hass, resource_url)
        data["frontend_registration_mode"] = mode
        data["frontend_resources_registered"] = True
        data["frontend_state"] = "ready"
        _LOGGER.info(
            "[Frontend] Đã sẵn sàng 4 thẻ + visual editors (%s) trong %.3fs; URL=%s",
            mode, time.monotonic() - t0, resource_url,
        )
    except Exception as err:
        data["frontend_state"] = "failed"
        data["frontend_resources_registered"] = False
        data["frontend_error"] = f"{type(err).__name__}: {err}"
        _LOGGER.exception(
            "[Frontend] Đăng ký Lovelace thất bại; các sensor và dịch vụ "
            "âm lịch vẫn hoạt động. Xem Diagnostics hoặc bật DEBUG để kiểm tra."
        )
    finally:
        data["frontend_registration_seconds"] = round(time.monotonic() - t0, 4)


@callback
def _schedule_frontend_after_start(hass: HomeAssistant) -> None:
    """Arrange noncritical frontend work AFTER startup, exactly once."""
    data = hass.data.setdefault(DOMAIN, {})
    if data.get("frontend_task_scheduled"):
        return
    data["frontend_task_scheduled"] = True
    data["frontend_state"] = "waiting_for_start"

    @callback
    def start_background(_event: Any = None) -> None:
        hass.async_create_background_task(
            _async_register_frontend_resources(hass),
            "am_lich_viet_nam_frontend_registration",
            eager_start=False,
        )

    if hass.state == CoreState.running:
        start_background()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start_background)
    _LOGGER.debug("[Startup] Lovelace resource registration postponed until HA started")


def _get_date_details(jd: int, lunar_obj: Any) -> dict[str, Any]:
    """Build detailed calendar information for an action response."""
    can_chi_day, can_chi_month, can_chi_year = get_can_chi_day_month_year(
        lunar_obj
    )
    day_info = NGAY_THONG_TIN.get(can_chi_day, {})
    return {
        "lunar_day": lunar_obj.day,
        "month_name": get_month_name(lunar_obj.month, lunar_obj.leap == 1),
        "can_chi_day": can_chi_day,
        "can_chi_month": can_chi_month,
        "can_chi_year": can_chi_year,
        "tiet_khi": get_tiet_khi(jd),
        "gio_hoang_dao": get_gio_hoang_dao(jd),
        "gio_hac_dao": get_gio_hac_dao(jd),
        "huong_xuat_hanh": get_huong_xuat_hanh(jd),
        "thap_nhi_truc": get_thap_nhi_truc(jd),
        "nhi_thap_bat_tu": get_nhi_thap_bat_tu(jd),
        "ngay_mo_ta": day_info.get("moTa", ""),
        "ngay_chi_tiet": day_info.get("chiTiet", []),
    }


def _convert_date(data: dict[str, Any]) -> dict[str, Any]:
    """Convert a date synchronously outside the Home Assistant event loop."""
    conversion_type = data["conversion_type"]
    day = int(data["day"])
    month = int(data["month"])
    year = int(data["year"])

    if conversion_type == "solar_to_lunar":
        try:
            solar_date = date(year, month, day)
        except ValueError as err:
            raise ValueError(
                f"Ngày dương lịch {day}/{month}/{year} không tồn tại"
            ) from err

        lunar = get_lunar_date(day, month, year)
        if not lunar:
            raise ValueError("Ngày nằm ngoài phạm vi hỗ trợ 1800-2199")

        year_can_chi = get_year_can_chi(lunar.year)
        leap_month = get_lunar_leap_info(lunar.year)
        response: dict[str, Any] = {
            "ngay": lunar.day,
            "thang": lunar.month,
            "nam": lunar.year,
            "nam_can_chi": year_can_chi,
            "thu": THU[solar_date.weekday()],
            "ngay_duong_lich": f"{day}/{month}/{year}",
            "ngay_am_lich": (
                f"{lunar.day}/{lunar.month}/{lunar.year}"
                + (" (Nhuận)" if lunar.leap == 1 else "")
            ),
            "details": _get_date_details(lunar.jd, lunar),
        }

        if leap_month > 0:
            message = (
                f"Năm âm lịch {year_can_chi} ({lunar.year}) "
                f"có nhuận tháng {leap_month}."
            )
            if lunar.month == leap_month:
                message += " Tháng bạn tra trùng ngay vào tháng Nhuận này!"
                both_solar, _ = lunar_to_solar_extended(
                    lunar.day, lunar.month, lunar.year
                )
                if lunar.leap == 1:
                    if "regular" in both_solar:
                        response["ngay_duong_thang_thuong"] = both_solar[
                            "regular"
                        ]["ngay_duong_lich"]
                    response["ngay_duong_thang_nhuan"] = f"{day}/{month}/{year}"
                else:
                    response["ngay_duong_thang_thuong"] = f"{day}/{month}/{year}"
                    if "leap" in both_solar:
                        response["ngay_duong_thang_nhuan"] = both_solar["leap"][
                            "ngay_duong_lich"
                        ]
            response["thong_bao_nhuan"] = message
        else:
            response["thong_bao_nhuan"] = (
                f"Năm âm lịch {year_can_chi} ({lunar.year}) không có tháng nhuận."
            )

        return response

    both_solar, leap_month = lunar_to_solar_extended(day, month, year)
    if not both_solar:
        raise ValueError(f"Ngày {day}/{month}/{year} âm lịch không tồn tại")

    default_result = both_solar.get("regular", both_solar.get("leap"))
    if not default_result:
        raise ValueError(f"Không thể quy đổi ngày {day}/{month}/{year} âm lịch")

    solar_date = date(
        default_result["nam"], default_result["thang"], default_result["ngay"]
    )
    lunar_for_details = get_lunar_date(
        default_result["ngay"],
        default_result["thang"],
        default_result["nam"],
    )
    year_can_chi = get_year_can_chi(year)
    response = {
        "ngay": default_result["ngay"],
        "thang": default_result["thang"],
        "nam": default_result["nam"],
        "nam_can_chi": year_can_chi,
        "thu": THU[solar_date.weekday()],
        "ngay_am_lich": f"{day}/{month}/{year}",
        "ngay_duong_lich": default_result["ngay_duong_lich"],
    }

    if lunar_for_details:
        response["details"] = _get_date_details(
            lunar_for_details.jd, lunar_for_details
        )

    if leap_month > 0:
        message = (
            f"Năm âm lịch {year_can_chi} ({year}) có nhuận tháng {leap_month}."
        )
        if month == leap_month:
            message += (
                " Tháng bạn đang quy đổi chính là tháng nhuận! "
                "Dưới đây là 2 kết quả:"
            )
            if "regular" in both_solar:
                response["ngay_duong_thang_thuong"] = both_solar["regular"][
                    "ngay_duong_lich"
                ]
            if "leap" in both_solar:
                response["ngay_duong_thang_nhuan"] = both_solar["leap"][
                    "ngay_duong_lich"
                ]
        response["thong_bao_nhuan"] = message
    else:
        response["thong_bao_nhuan"] = (
            f"Năm âm lịch {year_can_chi} ({year}) không có tháng nhuận."
        )

    return response


async def _async_handle_convert_date(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Handle the convert_date action."""
    try:
        result = await hass.async_add_executor_job(_convert_date, dict(call.data))
        _LOGGER.debug(
            "Quy đổi %s %s/%s/%s thành công",
            call.data["conversion_type"], call.data["day"],
            call.data["month"], call.data["year"],
        )
        return result
    except ValueError as err:
        _LOGGER.warning("Ngày yêu cầu quy đổi không hợp lệ: %s", err)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_date",
            translation_placeholders={"message": str(err)},
        ) from err
    except Exception as err:
        _LOGGER.exception("Không thể quy đổi ngày")
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="conversion_failed",
        ) from err


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register only the lightweight action; defer frontend to post-startup."""
    _schedule_frontend_after_start(hass)

    if not hass.services.has_service(DOMAIN, "convert_date"):

        async def async_handle_convert_date(call: ServiceCall) -> ServiceResponse:
            return await _async_handle_convert_date(hass, call)

        hass.services.async_register(
            DOMAIN,
            "convert_date",
            async_handle_convert_date,
            schema=SERVICE_CONVERT_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up a config entry without waiting for any calendar calculation."""
    start = time.monotonic()
    # async_setup() normally scheduled this; harmless fallback for direct entry loads.
    _schedule_frontend_after_start(hass)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        _LOGGER.exception(
            "[Startup] Không thể nạp sensor, entry=%s, type=%s",
            entry.entry_id, entry.data.get("event_type", "main"),
        )
        raise
    finally:
        elapsed = round((time.monotonic() - start) * 1000, 2)
        hass.data.setdefault(DOMAIN, {}).setdefault("entry_setup_ms", {})[
            entry.entry_id
        ] = elapsed
        log = _LOGGER.warning if elapsed > 500 else _LOGGER.debug
        log("[Startup] entry=%s: setup %.2f ms (không chờ tính âm lịch)", entry.entry_id, elapsed)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Unload sensor platform and cancel entry-owned background tasks."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    hass.data.get(DOMAIN, {}).get("entry_setup_ms", {}).pop(entry.entry_id, None)
    hass.data.get(DOMAIN, {}).get("sensor_refresh", {}).pop(entry.entry_id, None)
    _LOGGER.debug("[Startup] unloaded entry=%s", entry.entry_id)
