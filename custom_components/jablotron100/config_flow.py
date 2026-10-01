from __future__ import annotations
import asyncio
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import device_registry as dr, selector, translation
import re
import threading
import uuid
from typing import Any, Dict, List
import probatio as vol
from .code import validate_authorisation_code
from .const import (
	AUTODETECT_SERIAL_PORT,
	CommonSegmentData,
	CONF_COMMON_SEGMENTS,
	CONF_DEVICES,
	CONF_ENABLE_DEBUGGING,
	CONF_LOG_ALL_INCOMING_PACKETS,
	CONF_LOG_ALL_OUTCOMING_PACKETS,
	CONF_LOG_DEVICES_PACKETS,
	CONF_LOG_PG_OUTPUTS_PACKETS,
	CONF_LOG_SECTIONS_PACKETS,
	CONF_NUMBER_OF_DEVICES,
	CONF_NUMBER_OF_PG_OUTPUTS,
	CONF_PARTIALLY_ARMING_MODE,
	CONF_REQUIRE_CODE_TO_ARM,
	CONF_REQUIRE_CODE_TO_DISARM,
	CONF_SERIAL_PORT,
	CONF_UNIQUE_ID,
	DEFAULT_CONF_REQUIRE_CODE_TO_ARM,
	DEFAULT_CONF_REQUIRE_CODE_TO_DISARM,
	DOMAIN,
	DeviceType,
	EntityType,
	LOGGER,
	MAX_DEVICES,
	MAX_PG_OUTPUTS,
	MAX_SECTIONS,
	NAME,
	PACKET_SYSTEM_INFO,
	PartiallyArmingMode,
	STREAM_MAX_WORKERS,
	STREAM_PACKET_SIZE,
	STREAM_TIMEOUT,
	SystemInfo,
)
from .errors import (
	ModelNotDetected,
	ModelNotSupported,
	SerialPortNotDetected,
	ServiceUnavailable,
)
from .jablotron import Jablotron, JablotronAlarmControlPanel
from .stream import JablotronReadStream, open_serial_port


def check_serial_port(serial_port: str, stop_event: threading.Event | None = None) -> None:
	stop_event = stop_event or threading.Event()
	thread_pool_executor = ThreadPoolExecutor(max_workers=STREAM_MAX_WORKERS)

	def reader_thread() -> str | None:
		detected_model = None

		stream = JablotronReadStream(serial_port, stop_event)

		try:
			while not stop_event.is_set():
				raw_packet = stream.read(STREAM_PACKET_SIZE)
				if raw_packet is None:
					break
				if not raw_packet:
					raise ServiceUnavailable("Serial stream closed during port check")
				LOGGER.debug("Check serial port: {}".format(Jablotron.format_packet_to_string(raw_packet)))

				packets = Jablotron.get_packets_from_packet(raw_packet)
				for packet in packets:
					if (
						packet[:1] == PACKET_SYSTEM_INFO
						and Jablotron.bytes_to_int(packet[2:3]) == SystemInfo.MODEL.value
					):
						try:
							detected_model = Jablotron.decode_info_packet_string(packet)
							break
						except UnicodeDecodeError:
							# Will try again
							pass

				if detected_model is not None:
					break

				# Because of USB/IP
				stop_event.wait(1)

		finally:
			stream.close()

		return detected_model

	def writer_thread() -> None:
		while not stop_event.is_set():
			with open_serial_port(serial_port, "wb") as stream:
				stream.write(Jablotron.create_packet_get_system_info(SystemInfo.MODEL))

			stop_event.wait(1)

	try:
		reader = thread_pool_executor.submit(reader_thread)
		writer = thread_pool_executor.submit(writer_thread)

		futures: tuple[Future[Any], ...] = (reader, writer)
		done, _ = wait(futures, timeout=STREAM_TIMEOUT, return_when=FIRST_COMPLETED)
		if writer in done:
			writer.result()
		model = reader.result(0)

		if model is None:
			raise ModelNotDetected

		if not re.match(r"^JA-1((0[013678])|4)", model):
			LOGGER.debug("Unsupported model: {}", model)
			raise ModelNotSupported("Model {} not supported".format(model))

	except (IndexError, FileNotFoundError, IsADirectoryError, UnboundLocalError, OSError) as ex:
		LOGGER.exception("Service unavailable: %s", ex)
		raise ServiceUnavailable

	finally:
		stop_event.set()
		thread_pool_executor.shutdown(wait=True, cancel_futures=True)


def get_devices_fields(number_of_devices: int, default_values: List | None = None) -> OrderedDict:
	if default_values is None:
		default_values = [DeviceType.EMPTY] * number_of_devices

	device_types = []
	for device_type in DeviceType:
		if device_type != DeviceType.CENTRAL_UNIT:
			device_types.append(device_type)

	fields = OrderedDict()

	for i in range(1, number_of_devices + 1):
		default_value = None

		default_value_index = i - 1
		if default_value_index < len(default_values):
			default_value = DeviceType(default_values[default_value_index])

		# vol.In(devices_values)
		fields[vol.Required("device_{:03}".format(i), default=default_value)] = selector.SelectSelector(
			selector.SelectSelectorConfig(
				options=device_types,
				mode=selector.SelectSelectorMode.DROPDOWN,
				translation_key="device_type",
			),
		)

	return fields


def create_range_validation(minimum: int, maximum: int):
	return vol.All(vol.Coerce(int), vol.Range(min=minimum, max=maximum))


# Localized labels for the common-segments action SelectSelector. The labels
# include dynamic parts (segment name, sections), so HA's translation_key
# pathway can't handle them — picked at runtime from hass.config.language.
_ACTION_LABELS: Dict[str, Dict[str, str]] = {
	"en": {
		"add": "+ Add common segment",
		"edit": "✎ Edit: {name} ({sections})",
		"remove": "✕ Remove: {name}",
		"done": "✓ Done",
	},
	"sk": {
		"add": "+ Pridať spoločný segment",
		"edit": "✎ Upraviť: {name} ({sections})",
		"remove": "✕ Odstrániť: {name}",
		"done": "✓ Hotovo",
	},
	"cs": {
		"add": "+ Přidat společný segment",
		"edit": "✎ Upravit: {name} ({sections})",
		"remove": "✕ Odstranit: {name}",
		"done": "✓ Hotovo",
	},
}


class JablotronConfigFlow(ConfigFlow, domain=DOMAIN):
	_config_entry: ConfigEntry | None
	_config: Dict[str, Any]

	@staticmethod
	@callback
	def async_get_options_flow(config_entry: ConfigEntry) -> JablotronOptionsFlow:
		return JablotronOptionsFlow(config_entry)

	async def _async_check_serial_port(self, serial_port: str) -> None:
		stop_event = threading.Event()
		future = self.hass.async_add_executor_job(check_serial_port, serial_port, stop_event)
		try:
			await asyncio.shield(future)
		finally:
			stop_event.set()
			await asyncio.shield(asyncio.gather(future, return_exceptions=True))

	async def async_step_user(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		errors: Dict[str, str] = {}
		data_schema = vol.Schema(
			{
				vol.Required(CONF_SERIAL_PORT, default=AUTODETECT_SERIAL_PORT): str,
				vol.Required(CONF_PASSWORD): str,
				vol.Optional(CONF_NUMBER_OF_DEVICES, default=0): create_range_validation(0, MAX_DEVICES),
				vol.Optional(CONF_NUMBER_OF_PG_OUTPUTS, default=0): create_range_validation(0, MAX_PG_OUTPUTS),
			}
		)

		if user_input is not None:
			try:
				validate_authorisation_code(user_input[CONF_PASSWORD])
			except ValueError:
				return self.async_show_form(
					step_id="user",
					data_schema=data_schema,
					errors={CONF_PASSWORD: "invalid_code"},
				)

			try:
				unique_id = user_input[CONF_SERIAL_PORT]

				await self.async_set_unique_id(unique_id)
				self._abort_if_unique_id_configured()

				if user_input[CONF_SERIAL_PORT] == AUTODETECT_SERIAL_PORT:
					serial_port = await self.hass.async_add_executor_job(Jablotron.detect_serial_port)

					if serial_port is None:
						LOGGER.error("No serial port found")
						raise SerialPortNotDetected
				else:
					serial_port = user_input[CONF_SERIAL_PORT]

				await self._async_check_serial_port(serial_port)

				self._config = {
					CONF_UNIQUE_ID: user_input[CONF_SERIAL_PORT],
					CONF_SERIAL_PORT: user_input[CONF_SERIAL_PORT],
					CONF_PASSWORD: user_input[CONF_PASSWORD],
					CONF_NUMBER_OF_DEVICES: user_input[CONF_NUMBER_OF_DEVICES],
					CONF_NUMBER_OF_PG_OUTPUTS: user_input[CONF_NUMBER_OF_PG_OUTPUTS],
					CONF_DEVICES: [],
				}

				if user_input[CONF_NUMBER_OF_DEVICES] == 0:
					return self.async_create_entry(title=NAME, data=self._config)

				return await self.async_step_devices()

			except AbortFlow as ex:
				return self.async_abort(reason=ex.reason)

			except ModelNotDetected:
				errors["base"] = "model_not_detected"

			except ModelNotSupported:
				errors["base"] = "model_not_supported"

			except SerialPortNotDetected:
				errors["base"] = "serial_port_not_detected"

			except ServiceUnavailable:
				errors["base"] = "service_unavailable"

			except Exception as ex:
				LOGGER.exception("Unknown error: %s", ex)
				LOGGER.error(
					"Unknown error connecting to %s at %s",
					NAME,
					user_input[CONF_SERIAL_PORT],
				)

				return self.async_abort(reason="unknown")

		return self.async_show_form(
			step_id="user",
			data_schema=data_schema,
			errors=errors,
		)

	async def async_step_devices(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		errors: Dict[str, str] = {}

		if user_input is not None:
			try:
				devices = []
				for device_number in sorted(user_input):
					devices.append(user_input[device_number])

				self._config[CONF_DEVICES] = devices

				return self.async_create_entry(title=NAME, data=self._config)

			except Exception as ex:
				LOGGER.exception("Unknown error: %s", ex)

				return self.async_abort(reason="unknown")

		fields = get_devices_fields(self._config[CONF_NUMBER_OF_DEVICES])

		return self.async_show_form(
			step_id="devices",
			data_schema=vol.Schema(fields),
			errors=errors,
		)

	async def async_step_reconfigure(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		self._config_entry = self.hass.config_entries.async_get_entry(
			self.context["entry_id"]
		)
		if self._config_entry is None:
			raise ValueError("Config entry not found")

		self._config = dict(self._config_entry.data)

		return await self.async_step_reconfigure_settings()

	async def async_step_reconfigure_settings(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		errors: Dict[str, str] = {}

		if user_input is not None:
			validation_failed = False
			if user_input[CONF_PASSWORD] != "":
				try:
					validate_authorisation_code(user_input[CONF_PASSWORD])
				except ValueError:
					errors[CONF_PASSWORD] = "invalid_code"
					validation_failed = True

			previous_serial_port = self._config[CONF_SERIAL_PORT]
			new_serial_port = user_input[CONF_SERIAL_PORT]

			# Re-validate the serial port if the user changed it. Without this
			# check a typo (or a path that no longer points to a Jablotron USB
			# device) would only surface as a hard failure on the next restart.
			if not validation_failed and new_serial_port != previous_serial_port:
				try:
					if new_serial_port == AUTODETECT_SERIAL_PORT:
						detected_serial_port = await self.hass.async_add_executor_job(
							Jablotron.detect_serial_port,
						)
						if detected_serial_port is None:
							LOGGER.error("No serial port found")
							raise SerialPortNotDetected

						serial_port_to_check = detected_serial_port
					else:
						serial_port_to_check = new_serial_port

					await self._async_check_serial_port(serial_port_to_check)

				except ModelNotDetected:
					errors[CONF_SERIAL_PORT] = "model_not_detected"
					validation_failed = True
				except ModelNotSupported:
					errors[CONF_SERIAL_PORT] = "model_not_supported"
					validation_failed = True
				except SerialPortNotDetected:
					errors[CONF_SERIAL_PORT] = "serial_port_not_detected"
					validation_failed = True
				except ServiceUnavailable:
					errors[CONF_SERIAL_PORT] = "service_unavailable"
					validation_failed = True

			if not validation_failed:
				if CONF_UNIQUE_ID not in self._config:
					self._config[CONF_UNIQUE_ID] = self._config[CONF_SERIAL_PORT]
				self._config[CONF_SERIAL_PORT] = new_serial_port

				if user_input[CONF_PASSWORD] != "":
					self._config[CONF_PASSWORD] = user_input[CONF_PASSWORD]

				self._config[CONF_NUMBER_OF_DEVICES] = user_input[CONF_NUMBER_OF_DEVICES]
				self._config[CONF_DEVICES] = self._config[CONF_DEVICES][:user_input[CONF_NUMBER_OF_DEVICES]]
				self._config[CONF_NUMBER_OF_PG_OUTPUTS] = user_input[CONF_NUMBER_OF_PG_OUTPUTS]

				if user_input[CONF_NUMBER_OF_DEVICES] > 0:
					return await self.async_step_reconfigure_devices()

				return self._finish_reconfigure()

		fields: Dict[Any, Any] = {
			vol.Required(CONF_SERIAL_PORT, default=self._config[CONF_SERIAL_PORT]): str,
			vol.Optional(
				CONF_PASSWORD,
				default="",
			): str,
		}

		number_of_devices_validation = create_range_validation(0, MAX_DEVICES)

		if self._config[CONF_NUMBER_OF_DEVICES] > 0:
			fields[vol.Required(CONF_NUMBER_OF_DEVICES, default=self._config[CONF_NUMBER_OF_DEVICES])] = number_of_devices_validation
		else:
			fields[vol.Optional(CONF_NUMBER_OF_DEVICES, default=self._config[CONF_NUMBER_OF_DEVICES])] = number_of_devices_validation

		configured_number_of_pg_outputs = self._config[CONF_NUMBER_OF_PG_OUTPUTS] if CONF_NUMBER_OF_PG_OUTPUTS in self._config else 0
		number_of_pg_outputs_validation = create_range_validation(0, MAX_PG_OUTPUTS)

		if configured_number_of_pg_outputs > 0:
			fields[vol.Required(CONF_NUMBER_OF_PG_OUTPUTS, default=configured_number_of_pg_outputs)] = number_of_pg_outputs_validation
		else:
			fields[vol.Optional(CONF_NUMBER_OF_PG_OUTPUTS, default=configured_number_of_pg_outputs)] = number_of_pg_outputs_validation

		return self.async_show_form(
			step_id="reconfigure_settings",
			data_schema=vol.Schema(fields),
			errors=errors,
		)

	async def async_step_reconfigure_devices(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		if user_input is not None:
			devices = []
			for device_number in sorted(user_input):
				devices.append(user_input[device_number])

			self._config[CONF_DEVICES] = devices

			return self._finish_reconfigure()

		fields = get_devices_fields(self._config[CONF_NUMBER_OF_DEVICES], self._config[CONF_DEVICES])

		return self.async_show_form(
			step_id="reconfigure_devices",
			data_schema=vol.Schema(fields),
		)

	def _finish_reconfigure(self) -> ConfigFlowResult:
		assert self._config_entry

		return self.async_update_and_abort(
			self._config_entry,
			title=NAME,
			data_updates=self._config,
			reason="reconfigure_successful",
		)


class JablotronOptionsFlow(OptionsFlow):
	_options: Dict[str, Any]
	_config_entry: ConfigEntry
	_editing_segment_id: str | None = None

	def __init__(self, config_entry: ConfigEntry) -> None:
		self._config_entry = config_entry
		self._options = deepcopy(dict(config_entry.options))

	async def async_step_init(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		return self.async_show_menu(
			step_id="init",
			menu_options=["options", "common_segments", "debug"],
		)

	async def async_step_options(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		if user_input is not None:
			self._options[CONF_PARTIALLY_ARMING_MODE] = user_input[CONF_PARTIALLY_ARMING_MODE]
			self._options[CONF_REQUIRE_CODE_TO_DISARM] = user_input[CONF_REQUIRE_CODE_TO_DISARM]
			self._options[CONF_REQUIRE_CODE_TO_ARM] = user_input[CONF_REQUIRE_CODE_TO_ARM]

			return self._save()

		partially_arming_modes = []
		for partially_arming in PartiallyArmingMode:
			partially_arming_modes.append(partially_arming)

		return self.async_show_form(
			step_id="options",
			data_schema=vol.Schema(
				{
					vol.Required(
						CONF_PARTIALLY_ARMING_MODE,
						default=self._options.get(CONF_PARTIALLY_ARMING_MODE, PartiallyArmingMode.NIGHT_MODE.value),
					): selector.SelectSelector(
						selector.SelectSelectorConfig(
							options=partially_arming_modes,
							mode=selector.SelectSelectorMode.DROPDOWN,
							translation_key="partially_arming_mode",
						),
					),
					vol.Optional(
						CONF_REQUIRE_CODE_TO_DISARM,
						default=self._options.get(CONF_REQUIRE_CODE_TO_DISARM, DEFAULT_CONF_REQUIRE_CODE_TO_DISARM),
					): bool,
					vol.Optional(
						CONF_REQUIRE_CODE_TO_ARM,
						default=self._options.get(CONF_REQUIRE_CODE_TO_ARM, DEFAULT_CONF_REQUIRE_CODE_TO_ARM),
					): bool,
				}
			),
		)

	async def async_step_common_segments(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		# Hub step — lists currently configured common segments and lets the
		# user pick an action (add / edit / remove / save & exit). The actual
		# add/edit form lives in async_step_common_segment_form, which dispatches
		# back here on save.
		if user_input is not None:
			action = str(user_input.get("action", ""))

			if action == "add":
				self._editing_segment_id = None
				return await self.async_step_common_segment_form()

			if action.startswith("edit_"):
				self._editing_segment_id = action[len("edit_"):]
				return await self.async_step_common_segment_form()

			if action.startswith("remove_"):
				segment_id = action[len("remove_"):]
				segments = list(self._options.get(CONF_COMMON_SEGMENTS, []) or [])
				filtered = [s for s in segments if s.get(CommonSegmentData.ID.value) != segment_id]
				if len(filtered) != len(segments):
					self._options[CONF_COMMON_SEGMENTS] = filtered
					self._persist_options()
				return await self.async_step_common_segments()

			if action == "done":
				# Close cleanly via async_create_entry instead of async_abort so
				# the user gets the normal "Saved" toast rather than a popup
				# they have to dismiss. Auto-save has already persisted the
				# data, so HA's diff check inside async_update_entry will
				# short-circuit and skip the extra reload.
				return self._save()

		existing = self._options.get(CONF_COMMON_SEGMENTS, []) or []

		options: List[selector.SelectOptionDict] = [{"value": "add", "label": self._action_label("add")}]
		for i, seg in enumerate(existing):
			seg_id = str(seg.get(CommonSegmentData.ID.value, "") or "")
			if not seg_id:
				# Segment is in legacy/malformed shape — skip until the next
				# integration reload backfills an id for it.
				continue
			name = str(seg.get(CommonSegmentData.NAME.value, "") or f"#{i + 1}")
			sections_value = seg.get(CommonSegmentData.SECTIONS.value, []) or []
			sections_str = ", ".join(str(s) for s in sections_value) if sections_value else "—"
			options.append({"value": f"edit_{seg_id}", "label": self._action_label("edit", name=name, sections=sections_str)})
			options.append({"value": f"remove_{seg_id}", "label": self._action_label("remove", name=name)})
		options.append({"value": "done", "label": self._action_label("done")})

		return self.async_show_form(
			step_id="common_segments",
			data_schema=vol.Schema({
				vol.Required("action"): selector.SelectSelector(
					selector.SelectSelectorConfig(
						options=options,
						mode=selector.SelectSelectorMode.LIST,
					),
				),
			}),
		)

	async def async_step_common_segment_form(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		# Add (when _editing_segment_id is None) or edit (when set) a single
		# common segment. On save returns to the hub.
		errors: Dict[str, str] = {}
		existing = list(self._options.get(CONF_COMMON_SEGMENTS, []) or [])
		editing_id = self._editing_segment_id

		editing_index = -1
		if editing_id:
			for i, seg in enumerate(existing):
				if seg.get(CommonSegmentData.ID.value) == editing_id:
					editing_index = i
					break
			if editing_index < 0:
				# The segment being edited no longer exists (concurrent remove
				# from another tab, options file edit, …). Drop the stale
				# pointer and bounce back to the hub instead of silently
				# turning Edit into Add of an unrelated new segment.
				self._editing_segment_id = None
				return await self.async_step_common_segments()
		is_edit = editing_index >= 0

		name_default = ""
		sections_default: List[str] = []

		if is_edit:
			seg = existing[editing_index]
			name_default = str(seg.get(CommonSegmentData.NAME.value, "") or "")
			sections_default = [str(s) for s in seg.get(CommonSegmentData.SECTIONS.value, []) or []]

		if user_input is not None:
			name_default = str(user_input.get("name", "") or "").strip()
			sections_default = list(user_input.get("sections", []) or [])

			try:
				sections_int = [int(s) for s in sections_default]
			except (ValueError, TypeError):
				sections_int = []

			if not name_default:
				errors["name"] = "common_segments_name_required"
			if not sections_int:
				errors["sections"] = "common_segments_invalid_sections"

			if not errors:
				new_segment = {
					CommonSegmentData.ID.value: editing_id if is_edit else uuid.uuid4().hex[:8],
					CommonSegmentData.NAME.value: name_default,
					CommonSegmentData.SECTIONS.value: sections_int,
				}
				if is_edit:
					existing[editing_index] = new_segment
				else:
					existing.append(new_segment)
				self._options[CONF_COMMON_SEGMENTS] = existing
				self._editing_segment_id = None
				self._persist_options()
				return await self.async_step_common_segments()

		section_options = await self._get_section_selector_options(
			include=[int(s) for s in sections_default if str(s).isdigit()],
		)

		return self.async_show_form(
			step_id="common_segment_form",
			data_schema=vol.Schema({
				vol.Required("name", default=name_default): str,
				vol.Required("sections", default=sections_default): selector.SelectSelector(
					selector.SelectSelectorConfig(
						options=section_options,
						multiple=True,
						mode=selector.SelectSelectorMode.LIST,
					),
				),
			}),
			errors=errors,
		)

	async def _get_section_selector_options(self, include: List[int] | None = None) -> List[selector.SelectOptionDict]:
		# Build the dropdown of available sections, preferring whatever the
		# running Jablotron instance has detected. Each label tries to match
		# what HA shows for the section device in *Devices & Services*:
		#   1. user override (device.name_by_user) — wins, e.g. "Prízemie"
		#   2. localized device name from the integration's translations
		#   3. plain "Section N" as a last-resort fallback
		# This stays in sync with custom renames and with the HA UI language
		# without us hardcoding any of it.
		device_reg = dr.async_get(self.hass)

		try:
			translations = await translation.async_get_translations(
				self.hass, self.hass.config.language, "device", {DOMAIN}
			)
		except Exception:
			translations = {}

		section_name_template = translations.get(
			"component.{}.device.section.name".format(DOMAIN),
			"Section {sectionNo}",
		)

		def _default_label(section: int) -> str:
			try:
				return section_name_template.format(sectionNo=section)
			except (KeyError, IndexError):
				return "Section {}".format(section)

		labels: Dict[int, str] = {}
		try:
			jablotron = self._config_entry.runtime_data
			for control in jablotron.entities[EntityType.ALARM_CONTROL_PANEL].values():
				if not isinstance(control, JablotronAlarmControlPanel):
					continue

				label: str | None = None
				if control.hass_device is not None:
					# Section identifiers repeat on every panel, so the lookup has
					# to stay within this flow's own config entry.
					device = device_reg.async_get_device_by_identifier(
						(DOMAIN, control.hass_device.id),
						self._config_entry.entry_id,
					)
					if device is not None and device.name_by_user:
						label = device.name_by_user

				labels[control.section] = label or _default_label(control.section)
		except (AttributeError, KeyError):
			pass

		if include:
			for section in include:
				labels.setdefault(section, _default_label(section))

		if not labels:
			labels = {s: _default_label(s) for s in range(1, MAX_SECTIONS + 1)}

		return [{"value": str(s), "label": labels[s]} for s in sorted(labels.keys())]

	def _persist_options(self) -> None:
		# Push current self._options to the config entry without ending the flow.
		# Triggers options_update_listener which reloads the integration in
		# background so the new entities appear (or removed ones disappear).
		#
		# Home Assistant keeps the mapping it is given rather than copying it,
		# so it has to get its own copy. Handing over self._options would make
		# the entry share this flow's working state: the next change would
		# already be in the entry when it is saved, compare as equal, and
		# neither reload the integration nor be written to disk.
		self.hass.config_entries.async_update_entry(
			self._config_entry,
			options=deepcopy(self._options),
		)

	def _action_label(self, key: str, **kwargs: str) -> str:
		# HA SelectSelector only resolves translation_key for statically-known
		# option values, so dynamically generated edit_<N> / remove_<N> labels
		# can't go through strings.json. Localize them in Python instead by
		# picking the user's HA language; fall back to English.
		lang = (self.hass.config.language or "en").split("-")[0]
		template = _ACTION_LABELS.get(lang, _ACTION_LABELS["en"]).get(key) or _ACTION_LABELS["en"][key]
		return template.format(**kwargs) if kwargs else template

	async def async_step_debug(self, user_input: Dict[str, Any] | None = None) -> ConfigFlowResult:
		if user_input is not None:
			self._options[CONF_LOG_ALL_INCOMING_PACKETS] = user_input[CONF_LOG_ALL_INCOMING_PACKETS]
			self._options[CONF_LOG_ALL_OUTCOMING_PACKETS] = user_input[CONF_LOG_ALL_OUTCOMING_PACKETS]
			self._options[CONF_LOG_SECTIONS_PACKETS] = user_input[CONF_LOG_SECTIONS_PACKETS]
			self._options[CONF_LOG_PG_OUTPUTS_PACKETS] = user_input[CONF_LOG_PG_OUTPUTS_PACKETS]
			self._options[CONF_LOG_DEVICES_PACKETS] = user_input[CONF_LOG_DEVICES_PACKETS]

			if (
				self._options[CONF_LOG_ALL_INCOMING_PACKETS]
				or self._options[CONF_LOG_ALL_OUTCOMING_PACKETS]
				or self._options[CONF_LOG_SECTIONS_PACKETS]
				or self._options[CONF_LOG_PG_OUTPUTS_PACKETS]
				or self._options[CONF_LOG_DEVICES_PACKETS]
			):
				self._options[CONF_ENABLE_DEBUGGING] = True
			else:
				self._options[CONF_ENABLE_DEBUGGING] = False

			return self._save()

		return self.async_show_form(
			step_id="debug",
			data_schema=vol.Schema(
				{
					vol.Optional(
						CONF_LOG_ALL_INCOMING_PACKETS,
						default=self._options.get(CONF_LOG_ALL_INCOMING_PACKETS, False),
					): bool,
					vol.Optional(
						CONF_LOG_ALL_OUTCOMING_PACKETS,
						default=self._options.get(CONF_LOG_ALL_OUTCOMING_PACKETS, False),
					): bool,
					vol.Optional(
						CONF_LOG_SECTIONS_PACKETS,
						default=self._options.get(CONF_LOG_SECTIONS_PACKETS, False),
					): bool,
					vol.Optional(
						CONF_LOG_PG_OUTPUTS_PACKETS,
						default=self._options.get(CONF_LOG_PG_OUTPUTS_PACKETS, False),
					): bool,
					vol.Optional(
						CONF_LOG_DEVICES_PACKETS,
						default=self._options.get(CONF_LOG_DEVICES_PACKETS, False),
					): bool,
				}
			),
		)

	def _save(self) -> ConfigFlowResult:
		return self.async_create_entry(title=NAME, data=self._options)
