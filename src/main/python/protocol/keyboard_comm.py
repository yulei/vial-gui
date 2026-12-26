# SPDX-License-Identifier: GPL-2.0-or-later
import struct
import json
import lzma
from collections import OrderedDict

from keycodes.keycodes import RESET_KEYCODE, Keycode, recreate_keyboard_keycodes
from kle_serial import Serial as KleSerial
from protocol.alt_repeat_key import ProtocolAltRepeatKey
from protocol.combo import ProtocolCombo
from protocol.constants import CMD_VIA_GET_PROTOCOL_VERSION, CMD_VIA_GET_KEYBOARD_VALUE, CMD_VIA_SET_KEYBOARD_VALUE, \
    CMD_VIA_SET_KEYCODE, CMD_VIA_LIGHTING_SET_VALUE, CMD_VIA_LIGHTING_GET_VALUE, CMD_VIA_LIGHTING_SAVE, \
    CMD_VIA_GET_LAYER_COUNT, CMD_VIA_KEYMAP_GET_BUFFER, CMD_VIA_VIAL_PREFIX, VIA_LAYOUT_OPTIONS, \
    VIA_SWITCH_MATRIX_STATE, QMK_BACKLIGHT_BRIGHTNESS, QMK_BACKLIGHT_EFFECT, QMK_RGBLIGHT_BRIGHTNESS, \
    QMK_RGBLIGHT_EFFECT, QMK_RGBLIGHT_EFFECT_SPEED, QMK_RGBLIGHT_COLOR, VIALRGB_GET_INFO, VIALRGB_GET_MODE, \
    VIALRGB_GET_SUPPORTED, VIALRGB_SET_MODE, CMD_VIAL_GET_KEYBOARD_ID, CMD_VIAL_GET_SIZE, CMD_VIAL_GET_DEFINITION, \
    CMD_VIAL_GET_ENCODER, CMD_VIAL_SET_ENCODER, CMD_VIAL_GET_UNLOCK_STATUS, CMD_VIAL_UNLOCK_START, CMD_VIAL_UNLOCK_POLL, \
    CMD_VIAL_LOCK, CMD_VIAL_QMK_SETTINGS_QUERY, CMD_VIAL_QMK_SETTINGS_GET, CMD_VIAL_QMK_SETTINGS_SET, \
    CMD_VIAL_QMK_SETTINGS_RESET, BUFFER_FETCH_CHUNK, VIAL_PROTOCOL_QMK_SETTINGS
from protocol.dynamic import ProtocolDynamic
from protocol.key_override import ProtocolKeyOverride
from protocol.macro import ProtocolMacro
from protocol.tap_dance import ProtocolTapDance
from amk.protocol import ProtocolAmk, RGB_TYPE_MATRIX, RGB_TYPE_STRIP, RGB_TYPE_GRID, RGB_TYPE_INDICATOR
from unlocker import Unlocker
from util import MSG_LEN, hid_send

SUPPORTED_VIA_PROTOCOL = [-1, 9]
SUPPORTED_VIAL_PROTOCOL = [-1, 0, 1, 2, 3, 4, 5, 6]


class ProtocolError(Exception):
    pass


class Keyboard(ProtocolMacro, ProtocolDynamic, ProtocolTapDance, ProtocolCombo, ProtocolKeyOverride, ProtocolAltRepeatKey, ProtocolAmk):
    """ Low-level communication with a vial-enabled keyboard """

    def __init__(self, dev, usb_send=hid_send):
        self.dev = dev
        self.usb_send = usb_send
        self.definition = None

        # n.b. using OrderedDict here to make order of layout requests consistent for tests
        self.rowcol = OrderedDict()
        self.encoderpos = OrderedDict()
        self.encoder_count = 0
        self.layout = dict()
        self.encoder_layout = dict()
        self.rows = self.cols = self.layers = 0
        self.layout_labels = None
        self.layout_options = -1
        self.keys = []
        self.encoders = []
        self.vibl = False
        self.custom_keycodes = None
        self.midi = None

        self.lighting_qmk_rgblight = self.lighting_qmk_backlight = self.lighting_vialrgb = False

        # underglow
        self.underglow_brightness = self.underglow_effect = self.underglow_effect_speed = -1
        self.underglow_color = (0, 0)
        # backlight
        self.backlight_brightness = self.backlight_effect = -1
        # vialrgb
        self.rgb_mode = self.rgb_speed = self.rgb_version = self.rgb_maximum_brightness = -1
        self.rgb_hsv = (0, 0, 0)
        self.rgb_supported_effects = set()

        self.via_protocol = self.vial_protocol = self.keyboard_id = -1

        self.lighting_amk_rgblight = False

    def reload(self, sideload_json=None):
        """ Load information about the keyboard: number of layers, physical key layout """

        self.rowcol = OrderedDict()
        self.encoderpos = OrderedDict()
        self.layout = dict()
        self.encoder_layout = dict()

        self.reload_layout(sideload_json)
        self.reload_layers()

        self.reload_macros_early()
        self.reload_persistent_rgb()
        self.reload_rgb()
        self.reload_settings()

        self.reload_dynamic()

        # based on the number of macros, tapdance, etc, this will generate global keycode arrays
        recreate_keyboard_keycodes(self)

        # at this stage we have correct keycode info and can reload everything that depends on keycodes
        self.reload_keymap()
        self.reload_macros_late()
        self.reload_tap_dance()
        self.reload_combo()
        self.reload_key_override()
        self.reload_alt_repeat_key()

        self.reload_amk()

    def reload_amk(self):
        #reload nkro
        self.amk_nkro = False
        self.reload_nkro()

        self.amk_feature = {"datetime": False, "aux_display": False, "switch_type": False,"switch_state": False, 
                            "calibrate": False, "firmware": False, "rgb_matrix": False, "bright": False, "esp32at": False, "esp32at_test": False,
                            "use_custom_color": False}

        self.amk_rgb = []
        self.amk_rgb_led = {"protocol_v2":False, "total":0, "bright":0}
        self.amk_rgb_matrix = {}
        self.amk_rgb_strip = {}
        self.amk_rgb_grid = {}
        self.amk_rgb_indicator = {}
        self.amk_rgb_data = []
        self.amk_aux_display = {}
        self.amk_switch_states = []
        self.amk_esp32_state = {"ready": False, "connected": False, "ssid": "", "password": "", "ssid_count": 0, "ssid_list":{}} 

        if "amkFeature" in self.definition:
            for feature in self.definition["amkFeature"]:
                if feature == "datetime":
                    self.amk_feature["datetime"] = True

                if feature == "aux_display":
                    self.amk_feature["aux_display"]= True
                    self.amk_aux_display["width"] = 70
                    self.amk_aux_display["height"] = 40
                    self.amk_aux_display["mode"] = 0

                if isinstance(feature, dict):
                    if "esp32at" in feature:
                        self.amk_feature["esp32at"] = feature["esp32at"].get("enabled", False)
                        self.amk_feature[""] = feature["esp32at"].get("test_mode", False)
                        #print(feature)
                        #print("ESP32-AT feature enabled: {}, test mode: {}".format(self.amk_feature["esp32at"], self.amk_feature["esp32at_test"]))
                    if "aux_display_params" in feature:
                        self.amk_aux_display["width"] = feature["aux_display_params"]["width"]
                        self.amk_aux_display["height"] = feature["aux_display_params"]["height"]
                        self.amk_aux_display["mode"] = feature["aux_display_params"]["mode"]
                    if "rgb" in feature:
                        for r in feature["rgb"]:
                            rgb_inst = {"type": r["type"]}
                            rgb_inst["index"] = r["index"]
                            rgb_inst["start"] = r["start"]
                            rgb_inst["count"] = r["count"]
                            rgb_inst["leds"] = []
                            serial = KleSerial()
                            leds = serial.deserialize(r["leds"])
                            for led in leds.keys:
                                led.row = led.col = None
                                led.encoder_idx = led.encoder_dir = None
                                row, col = 0, 0
                                if led.labels[0] and "," in led.labels[0]:
                                    row, col = led.labels[0].split(",")
                                    row, col = int(row), int(col)
                                    led.row = row
                                    led.col = col
                                    #self.rowcol[(row, col)] = True
                                    led.layout_index = -1
                                    led.layout_option = -1
                                rgb_inst["leds"].append(led)
                            if rgb_inst["type"] == "matrix":
                                self.reload_amk_rgb_matrix()
                            self.amk_rgb.append(rgb_inst)
                    if "rgb_led" in feature:
                        self.amk_rgb_led["total"] = feature["rgb_led"]["total"]
                        if self.amk_rgb_led["total"] > 254:
                            self.amk_rgb_led["protocol_v2"] = True
                            print("Use RGB Protocol V2")
                        else:
                            print("Use RGB Protocol V1")

                        self.amk_rgb_data = [0] * self.amk_rgb_led["total"]
                        if "bright" in feature["rgb_led"]:
                            self.amk_rgb_led["bright"] = feature["rgb_led"]["bright"] 
                            self.amk_feature["bright"] = True
                        
                        if "use_custom_color" in feature["rgb_led"]:
                            self.amk_feature["use_custom_color"] = True
                            #print("Enable use custom color")

                    if "rgb_matrix" in feature:
                        self.amk_feature["rgb_matrix"] = True
                        self.amk_rgb_matrix["start"] = feature["rgb_matrix"]["start"]
                        self.amk_rgb_matrix["count"] = feature["rgb_matrix"]["count"]
                        self.amk_rgb_matrix["effects"] = feature["rgb_matrix"]["effects"]
                        if "animation" in feature["rgb_matrix"]:
                            self.amk_rgb_matrix["animation_file"] = True
                        else:
                            self.amk_rgb_matrix["animation_file"] = False

                        self.amk_rgb_matrix["leds"] = {}
                        self.reload_amk_rgb_matrix()
                        self.reload_amk_rgb_params(RGB_TYPE_MATRIX)

                    if "rgb_strip" in feature:
                        self.amk_rgb_strip["config_start"] = feature["rgb_strip"]["config_start"]
                        self.amk_rgb_strip["start"] = feature["rgb_strip"]["start"]
                        self.amk_rgb_strip["count"] = feature["rgb_strip"]["count"]
                        self.amk_rgb_strip["strips"] = feature["rgb_strip"]["strips"]
                        self.amk_rgb_strip["effects"] = feature["rgb_strip"]["effects"]
                        self.amk_rgb_strip["post_process"] = feature["rgb_strip"].get("post_process", [])
                        self.amk_rgb_strip["layout"] = []
                        serial = KleSerial()
                        leds = serial.deserialize(feature["rgb_strip"]["layout"])
                        for led in leds.keys:
                            led.row = led.col = None
                            led.encoder_idx = led.encoder_dir = None
                            row, col = 0, 0
                            if led.labels[0] and "," in led.labels[0]:
                                row, col = led.labels[0].split(",")
                                row, col = int(row), int(col)
                                led.row = row
                                led.col = col
                                led.layout_index = -1
                                led.layout_option = -1
                            self.amk_rgb_strip["layout"].append(led)
                        self.amk_rgb_strip["leds"] = {}
                        self.reload_amk_rgb_strip()
                        self.reload_amk_rgb_params(RGB_TYPE_STRIP)

                    if "rgb_grid" in feature:
                        self.amk_rgb_grid["config_start"] = feature["rgb_grid"]["config_start"]
                        self.amk_rgb_grid["start"] = feature["rgb_grid"]["start"]
                        self.amk_rgb_grid["count"] = feature["rgb_grid"]["count"]
                        self.amk_rgb_grid["grids"] = feature["rgb_grid"]["grids"]
                        self.amk_rgb_grid["effects"] = feature["rgb_grid"]["effects"]
                        self.amk_rgb_grid["layout"] = []
                        serial = KleSerial()
                        leds = serial.deserialize(feature["rgb_grid"]["layout"])
                        for led in leds.keys:
                            led.row = led.col = None
                            led.encoder_idx = led.encoder_dir = None
                            row, col = 0, 0
                            if led.labels[0] and "," in led.labels[0]:
                                row, col = led.labels[0].split(",")
                                row, col = int(row), int(col)
                                led.row = row
                                led.col = col
                                led.layout_index = -1
                                led.layout_option = -1
                            self.amk_rgb_grid["layout"].append(led)
                        self.amk_rgb_grid["leds"] = {}
                        self.reload_amk_rgb_grid()
                        self.reload_amk_rgb_params(RGB_TYPE_GRID)

                    if "rgb_indicator" in feature:
                        if "layout" in feature["rgb_indicator"]:
                            if "on_off" in feature["rgb_indicator"]:
                                self.amk_rgb_indicator["on_off"] = feature["rgb_indicator"]["on_off"]
                            else:
                                self.amk_rgb_indicator["on_off"] = False

                            self.amk_rgb_indicator["layout"] = []
                            serial = KleSerial()
                            leds = serial.deserialize(feature["rgb_indicator"]["layout"])
                            for led in leds.keys:
                                led.row = led.col = None
                                led.encoder_idx = led.encoder_dir = None
                                row, col = 0, 0
                                if led.labels[0] and "," in led.labels[0]:
                                    row, col = led.labels[0].split(",")
                                    row, col = int(row), int(col)
                                    led.row = row
                                    led.col = col
                                    led.layout_index = -1
                                    led.layout_option = -1
                                self.amk_rgb_indicator["layout"].append(led)
                            self.amk_rgb_indicator["indicators"] = feature["rgb_indicator"]["leds"]
                            self.amk_rgb_indicator["leds"] = {}
                            self.reload_amk_rgb_indicators()

                    if "firmware" in feature:
                        self.amk_feature["firmware"]= True

        #reload apc/rt/dks/sensitivity
        if self.keyboard_type.startswith("ms") or self.keyboard_type == "ec":
            self.amk_pole = False
            self.amk_profile = 0
            self.amk_dks_disable = False
            self.keyboard_profile = 0
            self.amk_apcrt_scale = 10
            self.amk_apcrt_version = 1
            self.reload_ms_config()

            self.amk_snaptap = False
            if "amkFeature" in self.definition:
                for feature in self.definition["amkFeature"]:
                    if isinstance(feature, dict):
                        if "apcrtScale" in feature:
                            self.amk_apcrt_scale = feature.get("apcrtScale")
                            self.amk_apcrt_version = 2
                    else:
                        if feature == "snaptap":
                            self.amk_snaptap = True
                        elif feature == "switchType":
                            self.amk_feature["switch_type"] = True
                        elif feature == "switchState":
                            self.amk_feature["switch_state"] = True
                        elif feature == "calibrate":
                            self.amk_feature["calibrate"] = True
                        else:
                            print("unknown feature: {}".format(feature))

            self.amk_apc = [dict(), dict(), dict(), dict()]
            self.amk_rt = [dict(), dict(), dict(), dict()]
            self.amk_profile_count = 4 if self.keyboard_type == "ms_v2" else 1
            for i in range(self.amk_profile_count):
                self.reload_apc(i)
                self.reload_rt(i)

            self.amk_snaptap_count = 0
            self.amk_snaptap_index = 0
            self.amk_snaptap_keys = []
            if self.amk_snaptap:
                self.reload_snaptap()

            self.amk_dks = dict()
            self.reload_dks()

            self.amk_rt_sens = 80
            self.reload_rt_sensitivity()

            self.amk_top_sens = 100
            self.reload_top_sensitivity()

            self.amk_btm_sens = 150
            self.reload_bottom_sensitivity()

            self.amk_apc_sens = 80
            self.reload_apc_sensitivity()

            self.amk_noise_sens = 50
            self.reload_noise_sensitivity()

            if self.amk_feature["switch_type"]:
                self.reload_switch_type()

        #reload poll rate and debounce setting
        if self.keyboard_speed == "hs":
            self.amk_poll_rate = 0
            self.reload_poll_rate()
            if self.keyboard_type == "mx":
                self.amk_down_debounce = 0
                self.amk_up_debounce = 5
                self.reload_debounce()

        if self.keyboard_type == "mx_state":
            self.amk_down_debounce = 0
            self.amk_up_debounce = 5
            self.reload_debounce()

        #if "amk_rgb_matrix" in self.definition:
        #    self.amk_rgb_matrix["start"] = self.definition["amk_rgb_matrix"]["start"]
        #    self.amk_rgb_matrix["count"] = self.definition["amk_rgb_matrix"]["count"]
        #    self.reload_amk_rgb_matrix()

        #reload animation
        self.animations = {"format":[], "file":{}, "disk":{}, "transfer":""}
        if "animation" in self.definition:
            for anim in self.definition["animation"]["format"]:
                self.animations["format"].append({"name":anim["name"], "mode":anim["mode"], "suffix":anim["suffix"]})
            transfer = self.definition["animation"].get("transfer")
            if transfer is not None:
                self.animations["transfer"] = transfer

            self.reload_anim_file_list()
        

    def reload_layers(self):
        """ Get how many layers the keyboard has """

        self.layers = self.usb_send(self.dev, struct.pack("B", CMD_VIA_GET_LAYER_COUNT), retries=20)[1]

    def reload_via_protocol(self):
        data = self.usb_send(self.dev, struct.pack("B", CMD_VIA_GET_PROTOCOL_VERSION), retries=20)
        self.via_protocol = struct.unpack(">H", data[1:3])[0]

    def check_protocol_version(self):
        if self.via_protocol not in SUPPORTED_VIA_PROTOCOL or self.vial_protocol not in SUPPORTED_VIAL_PROTOCOL:
            raise ProtocolError()

    def reload_layout(self, sideload_json=None):
        """ Requests layout data from the current device """

        self.reload_via_protocol()

        self.sideload = False
        if sideload_json is not None:
            self.sideload = True
            payload = sideload_json
        else:
            # get keyboard identification
            data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_KEYBOARD_ID), retries=20)
            self.vial_protocol, self.keyboard_id = struct.unpack("<IQ", data[0:12])

            # get the size
            data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_SIZE), retries=20)
            sz = struct.unpack("<I", data[0:4])[0]

            # get the payload
            payload = b""
            block = 0
            while sz > 0:
                data = self.usb_send(self.dev, struct.pack("<BBI", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_DEFINITION, block),
                                     retries=20)
                if sz < MSG_LEN:
                    data = data[:sz]
                payload += data
                block += 1
                sz -= MSG_LEN

            payload = json.loads(lzma.decompress(payload))

        self.check_protocol_version()

        self.definition = payload

        if "vial" in payload:
            vial = payload["vial"]
            self.vibl = vial.get("vibl", False)
            self.midi = vial.get("midi", None)

        self.layout_labels = payload["layouts"].get("labels")

        self.rows = payload["matrix"]["rows"]
        self.cols = payload["matrix"]["cols"]

        self.custom_keycodes = payload.get("customKeycodes", None)
        self.keyboard_type = payload.get("keyboardType", "")
        self.keyboard_speed = payload.get("keyboardSpeed", None)

        serial = KleSerial()
        kb = serial.deserialize(payload["layouts"]["keymap"])

        self.keys = []
        self.encoders = []

        for key in kb.keys:
            key.row = key.col = None
            key.encoder_idx = key.encoder_dir = None
            if key.labels[4] == "e":
                idx, direction = key.labels[0].split(",")
                idx, direction = int(idx), int(direction)
                key.encoder_idx = idx
                key.encoder_dir = direction
                self.encoderpos[idx] = True
                self.encoder_count = max(self.encoder_count, idx + 1)
                self.encoders.append(key)
            elif key.decal or (key.labels[0] and "," in key.labels[0]):
                row, col = 0, 0
                if key.labels[0] and "," in key.labels[0]:
                    row, col = key.labels[0].split(",")
                    row, col = int(row), int(col)
                key.row = row
                key.col = col
                self.rowcol[(row, col)] = True
                self.keys.append(key)

            # bottom right corner determines layout index and option in this layout
            key.layout_index = -1
            key.layout_option = -1
            if key.labels[8]:
                idx, opt = key.labels[8].split(",")
                key.layout_index, key.layout_option = int(idx), int(opt)

    def reload_keymap(self):
        """ Load current key mapping from the keyboard """

        keymap = b""
        # calculate what the size of keymap will be and retrieve the entire binary buffer
        size = self.layers * self.rows * self.cols * 2
        for x in range(0, size, BUFFER_FETCH_CHUNK):
            offset = x
            sz = min(size - offset, BUFFER_FETCH_CHUNK)
            data = self.usb_send(self.dev, struct.pack(">BHB", CMD_VIA_KEYMAP_GET_BUFFER, offset, sz), retries=20)
            keymap += data[4:4+sz]

        for layer in range(self.layers):
            for row, col in self.rowcol.keys():
                if row >= self.rows or col >= self.cols:
                    raise RuntimeError("malformed vial.json, key references {},{} but matrix declares rows={} cols={}"
                                       .format(row, col, self.rows, self.cols))
                # determine where this (layer, row, col) will be located in keymap array
                offset = layer * self.rows * self.cols * 2 + row * self.cols * 2 + col * 2
                keycode = Keycode.serialize(struct.unpack(">H", keymap[offset:offset+2])[0])
                self.layout[(layer, row, col)] = keycode

        for layer in range(self.layers):
            for idx in self.encoderpos:
                data = self.usb_send(self.dev, struct.pack("BBBB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_ENCODER, layer, idx),
                                     retries=20)
                self.encoder_layout[(layer, idx, 0)] = Keycode.serialize(struct.unpack(">H", data[0:2])[0])
                self.encoder_layout[(layer, idx, 1)] = Keycode.serialize(struct.unpack(">H", data[2:4])[0])

        if self.layout_labels:
            data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_GET_KEYBOARD_VALUE, VIA_LAYOUT_OPTIONS),
                                 retries=20)
            self.layout_options = struct.unpack(">I", data[2:6])[0]

    def reload_persistent_rgb(self):
        """
            Reload RGB properties which are slow, and do not change while keyboard is plugged in
            e.g. VialRGB supported effects list
        """

        if "lighting" in self.definition:
            self.lighting_qmk_rgblight = self.definition["lighting"] in ["qmk_rgblight", "qmk_backlight_rgblight"]
            self.lighting_qmk_backlight = self.definition["lighting"] in ["qmk_backlight", "qmk_backlight_rgblight"]
            self.lighting_vialrgb = self.definition["lighting"] == "vialrgb"
            self.lighting_amk_rgblight = self.definition["lighting"] == "amk_rgblight"
            #print(self.definition["lighting"])

        if self.lighting_vialrgb:
            data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_LIGHTING_GET_VALUE, VIALRGB_GET_INFO),
                                 retries=20)[2:]
            self.rgb_version = data[0] | (data[1] << 8)
            if self.rgb_version != 1:
                raise RuntimeError("Unsupported VialRGB protocol ({}), update your Vial version to latest"
                                   .format(self.rgb_version))
            self.rgb_maximum_brightness = data[2]

            self.rgb_supported_effects = {0}
            max_effect = 0
            while max_effect < 0xFFFF:
                data = self.usb_send(self.dev, struct.pack("<BBH", CMD_VIA_LIGHTING_GET_VALUE, VIALRGB_GET_SUPPORTED,
                                                           max_effect))[2:]
                for x in range(0, len(data), 2):
                    value = int.from_bytes(data[x:x+2], byteorder="little")
                    if value != 0xFFFF:
                        self.rgb_supported_effects.add(value)
                    max_effect = max(max_effect, value)

    def reload_rgb(self):
        if self.lighting_qmk_rgblight:
            self.underglow_brightness = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_RGBLIGHT_BRIGHTNESS), retries=20)[2]
            self.underglow_effect = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_RGBLIGHT_EFFECT), retries=20)[2]
            self.underglow_effect_speed = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_RGBLIGHT_EFFECT_SPEED), retries=20)[2]
            color = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_RGBLIGHT_COLOR), retries=20)[2:4]
            # hue, sat
            self.underglow_color = (color[0], color[1])

        if self.lighting_qmk_backlight:
            self.backlight_brightness = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_BACKLIGHT_BRIGHTNESS), retries=20)[2]
            self.backlight_effect = self.usb_send(
                self.dev, struct.pack(">BB", CMD_VIA_LIGHTING_GET_VALUE, QMK_BACKLIGHT_EFFECT), retries=20)[2]

        if self.lighting_vialrgb:
            data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_LIGHTING_GET_VALUE, VIALRGB_GET_MODE),
                                 retries=20)[2:]
            self.rgb_mode = int.from_bytes(data[0:2], byteorder="little")
            self.rgb_speed = data[2]
            self.rgb_hsv = (data[3], data[4], data[5])

    def reload_settings(self):
        self.settings = dict()
        self.supported_settings = set()
        if self.vial_protocol < VIAL_PROTOCOL_QMK_SETTINGS:
            return
        cur = 0
        while cur != 0xFFFF:
            data = self.usb_send(self.dev, struct.pack("<BBH", CMD_VIA_VIAL_PREFIX, CMD_VIAL_QMK_SETTINGS_QUERY, cur),
                                 retries=20)
            for x in range(0, len(data), 2):
                qsid = int.from_bytes(data[x:x+2], byteorder="little")
                cur = max(cur, qsid)
                if qsid != 0xFFFF:
                    self.supported_settings.add(qsid)

        for qsid in self.supported_settings:
            from editor.qmk_settings import QmkSettings

            if not QmkSettings.is_qsid_supported(qsid):
                continue

            data = self.usb_send(self.dev, struct.pack("<BBH", CMD_VIA_VIAL_PREFIX, CMD_VIAL_QMK_SETTINGS_GET, qsid),
                                 retries=20)
            if data[0] == 0:
                self.settings[qsid] = QmkSettings.qsid_deserialize(qsid, data[1:])

    def set_key(self, layer, row, col, code):
        key = (layer, row, col)
        if self.layout[key] != code:
            if code == RESET_KEYCODE:
                Unlocker.unlock(self)

            self.usb_send(self.dev, struct.pack(">BBBBH", CMD_VIA_SET_KEYCODE, layer, row, col,
                                                Keycode.deserialize(code)), retries=20)
            self.layout[key] = code

    def set_encoder(self, layer, index, direction, code):
        key = (layer, index, direction)
        if self.encoder_layout[key] != code:
            if code == RESET_KEYCODE:
                Unlocker.unlock(self)

            self.usb_send(self.dev, struct.pack(">BBBBBH", CMD_VIA_VIAL_PREFIX, CMD_VIAL_SET_ENCODER,
                                                layer, index, direction, Keycode.deserialize(code)), retries=20)
            self.encoder_layout[key] = code

    def set_layout_options(self, options):
        if self.layout_options != -1 and self.layout_options != options:
            self.layout_options = options
            self.usb_send(self.dev, struct.pack(">BBI", CMD_VIA_SET_KEYBOARD_VALUE, VIA_LAYOUT_OPTIONS, options),
                          retries=20)

    def set_qmk_rgblight_brightness(self, value):
        self.underglow_brightness = value
        self.usb_send(self.dev, struct.pack(">BBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_RGBLIGHT_BRIGHTNESS, value),
                      retries=20)

    def set_qmk_rgblight_effect(self, index):
        self.underglow_effect = index
        self.usb_send(self.dev, struct.pack(">BBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_RGBLIGHT_EFFECT, index),
                      retries=20)

    def set_qmk_rgblight_effect_speed(self, value):
        self.underglow_effect_speed = value
        self.usb_send(self.dev, struct.pack(">BBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_RGBLIGHT_EFFECT_SPEED, value),
                      retries=20)

    def set_qmk_rgblight_color(self, h, s, v):
        self.set_qmk_rgblight_brightness(v)
        self.usb_send(self.dev, struct.pack(">BBBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_RGBLIGHT_COLOR, h, s))

    def set_qmk_backlight_brightness(self, value):
        self.backlight_brightness = value
        self.usb_send(self.dev, struct.pack(">BBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_BACKLIGHT_BRIGHTNESS, value))

    def set_qmk_backlight_effect(self, value):
        self.backlight_effect = value
        self.usb_send(self.dev, struct.pack(">BBB", CMD_VIA_LIGHTING_SET_VALUE, QMK_BACKLIGHT_EFFECT, value))

    def save_rgb(self):
        self.usb_send(self.dev, struct.pack(">B", CMD_VIA_LIGHTING_SAVE), retries=20)

    def save_layout(self):
        """ Serializes current layout to a binary """

        data = {"version": 1, "uid": self.keyboard_id}

        layout = []
        for l in range(self.layers):
            layer = []
            layout.append(layer)
            for r in range(self.rows):
                row = []
                layer.append(row)
                for c in range(self.cols):
                    val = self.layout.get((l, r, c), -1)
                    row.append(val)

        encoder_layout = []
        for l in range(self.layers):
            layer = []
            for e in range(self.encoder_count):
                cw = (l, e, 0)
                ccw = (l, e, 1)
                layer.append([self.encoder_layout.get(cw, -1),
                              self.encoder_layout.get(ccw, -1)])
            encoder_layout.append(layer)

        data["layout"] = layout
        data["encoder_layout"] = encoder_layout
        data["layout_options"] = self.layout_options
        data["macro"] = self.save_macro()
        data["vial_protocol"] = self.vial_protocol
        data["via_protocol"] = self.via_protocol
        data["tap_dance"] = self.save_tap_dance()
        data["combo"] = self.save_combo()
        data["key_override"] = self.save_key_override()
        data["alt_repeat_key"] = self.save_alt_repeat_key()
        data["settings"] = self.settings

        return json.dumps(data).encode("utf-8")

    def restore_layout(self, data):
        """ Restores saved layout """

        data = json.loads(data.decode("utf-8"))

        # restore keymap
        for l, layer in enumerate(data["layout"]):
            for r, row in enumerate(layer):
                for c, code in enumerate(row):
                    if (l, r, c) in self.layout:
                        self.set_key(l, r, c, Keycode.serialize(Keycode.deserialize(code)))

        # restore encoders
        for l, layer in enumerate(data["encoder_layout"]):
            for e, encoder in enumerate(layer):
                self.set_encoder(l, e, 0, Keycode.serialize(Keycode.deserialize(encoder[0])))
                self.set_encoder(l, e, 1, Keycode.serialize(Keycode.deserialize(encoder[1])))

        self.set_layout_options(data["layout_options"])
        self.restore_macros(data.get("macro"))

        self.restore_tap_dance(data.get("tap_dance", []))
        self.restore_combo(data.get("combo", []))
        self.restore_key_override(data.get("key_override", []))
        self.restore_alt_repeat_key(data.get("alt_repeat_key", []))

        for qsid, value in data.get("settings", dict()).items():
            from editor.qmk_settings import QmkSettings

            qsid = int(qsid)
            if QmkSettings.is_qsid_supported(qsid):
                self.qmk_settings_set(qsid, value)

    def reset(self):
        self.usb_send(self.dev, struct.pack("B", 0xB))
        self.dev.close()

    def get_uid(self):
        """ Retrieve UID from the keyboard, explicitly sending a query packet """
        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_KEYBOARD_ID), retries=20)
        keyboard_id = data[4:12]
        return keyboard_id

    def get_unlock_status(self, retries=20):
        # VIA keyboards are always unlocked
        if self.vial_protocol < 0:
            return 1

        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_UNLOCK_STATUS),
                             retries=retries)
        return data[0]

    def get_unlock_in_progress(self):
        # VIA keyboards are never being unlocked
        if self.vial_protocol < 0:
            return 0

        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_UNLOCK_STATUS), retries=20)
        return data[1]

    def get_unlock_keys(self):
        """ Return keys users have to hold to unlock the keyboard as a list of rowcols """

        # VIA keyboards don't have unlock keys
        if self.vial_protocol < 0:
            return []

        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_GET_UNLOCK_STATUS), retries=20)
        rowcol = []
        for x in range(15):
            row = data[2 + x * 2]
            col = data[3 + x * 2]
            if row != 255 and col != 255:
                rowcol.append((row, col))
        return rowcol

    def unlock_start(self):
        if self.vial_protocol < 0:
            return

        self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_UNLOCK_START), retries=20)

    def unlock_poll(self):
        if self.vial_protocol < 0:
            return b""

        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_UNLOCK_POLL), retries=20)
        return data

    def lock(self):
        if self.vial_protocol < 0:
            return

        self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_LOCK), retries=20)

    def matrix_poll(self):
        if self.via_protocol < 0:
            return

        data = self.usb_send(self.dev, struct.pack("BB", CMD_VIA_GET_KEYBOARD_VALUE, VIA_SWITCH_MATRIX_STATE),
                             retries=3)
        return data

    def qmk_settings_set(self, qsid, value):
        from editor.qmk_settings import QmkSettings
        self.settings[qsid] = value
        data = self.usb_send(self.dev, struct.pack("<BBH", CMD_VIA_VIAL_PREFIX, CMD_VIAL_QMK_SETTINGS_SET, qsid)
                             + QmkSettings.qsid_serialize(qsid, value),
                             retries=20)
        return data[0]

    def qmk_settings_reset(self):
        self.usb_send(self.dev, struct.pack("BB", CMD_VIA_VIAL_PREFIX, CMD_VIAL_QMK_SETTINGS_RESET))

    def _vialrgb_set_mode(self):
        self.usb_send(self.dev, struct.pack("BBHBBBB", CMD_VIA_LIGHTING_SET_VALUE, VIALRGB_SET_MODE,
                                            self.rgb_mode, self.rgb_speed,
                                            self.rgb_hsv[0], self.rgb_hsv[1], self.rgb_hsv[2]))

    def set_vialrgb_brightness(self, value):
        self.rgb_hsv = (self.rgb_hsv[0], self.rgb_hsv[1], value)
        self._vialrgb_set_mode()

    def set_vialrgb_speed(self, value):
        self.rgb_speed = value
        self._vialrgb_set_mode()

    def set_vialrgb_mode(self, value):
        self.rgb_mode = value
        self._vialrgb_set_mode()

    def set_vialrgb_color(self, h, s, v):
        self.rgb_hsv = (h, s, v)
        self._vialrgb_set_mode()
