# Automatic F750 discovery

Home Assistant's built-in myUplink integration derives display names from API parameter names, prefixes entity names with device names, and permits user renames. Hardcoded `sensor.nibe_f750_*` names therefore cannot reliably work across installations.

Instead the card reads the Home Assistant entity and device registries over the authenticated Home Assistant WebSocket connection. It filters for `platform: myuplink`, selects one device and matches parameter IDs against the integration's unique ID format: `<myUplink device ID>-<parameter ID>`. Renaming an entity does not change this identity. No myUplink API requests or credentials are added.

The card excludes disabled entities and other integrations, scopes every match to one device, and leaves ambiguous matches unmapped. With multiple devices, it selects a unique F750 model if possible, otherwise asks the user to choose. A device selection stays for that card instance; optional `device_id:` in YAML pins a Home Assistant device registry ID across reloads. Multiple cards can target different devices. Reload the dashboard after enabling missing entities.

| Card reading / control | F750 parameter | Meaning |
| --- | --- | --- |
| Outdoor | 40004 | BT1 outdoor temperature |
| Indoor | 40033 | BT50 room temperature, system 1 |
| Hot water | 40013 | BT7 tank display sensor; not substituted with BT6 |
| Supply | 40008 | BT2 heating supply, system 1 |
| Return | 40012 | BT3 return |
| Extract air | 40025 | BT20 exhaust/extract air before recovery |
| Discharge air | 40026 | BT21 vented air after recovery |
| Evaporator | 40020 | BT16 evaporator |
| Condenser outlet | 40019 | BT15 refrigerant liquid line; not BT12 heating-water outlet |
| Compressor status | 43427, fallback 43435 | Explicit stopped/off status suppresses animation even with a stale positive frequency |
| Shower minutes | Name only | Explicit shower time/minutes/duration sensor, units min/s/h required |
| Compressor | 43136 | Actual frequency; not requested/target/min/max frequency |
| Auxiliary heater | 43084 | Internal electrical addition power |
| Operation | 49994 | Current priority |
| Condenser water outlet | 40017 | BT12, before auxiliary heating |
| Reference airflow | 43124 | `reference_air_speed_sensor`, reference airflow / airflow ref aliases; sensible-Q estimate requires physical volume/time units |
| Airflow | 40050 | BS1, requires physical volume/time units (unitless readings are not assumed to be m³/h) |
| Exhaust fan speed | — | `sensor.vp_exhaust_air_fan_speed` or a matching GQ2 exhaust fan speed name on the selected device |
| Tank control temperature | 40014 | BT6, separate from BT7 |
| Hot gas / suction | 40018 / 40022 | BT14 after compressor / BT17 before compressor |
| Heating flow / return | 40047 / 40048 | BT61 / BT62 after buffer |
| Heater outlet | Name only | Explicit BT63 designation, no numeric register guessed |

The register list documents the F750 parameter semantics; it does not guarantee every parameter is exposed by every myUplink firmware/API version. When a parameter ID is unrecognized, sensor discovery tries explicit measurement-name aliases against the registry original name, custom name, current friendly name and entity ID. For example, `sensor.vp_current_compressor_frequency` matches current compressor frequency. All candidates must still belong to the selected myUplink device and be enabled. Compressor target, requested, minimum and maximum names are excluded. Multiple matching candidates remain unmapped. This card is read-only; it does not discover writable controls. Missing sensors may be disabled, unavailable from the cloud, or absent in the installation. The card does not enable entities itself. Indoor temperature requires a room sensor. COP and total electrical input remain optional mappings of separately measured/calculated entities. Compressor P is now explicitly estimated from actual frequency and BT12 using the owner-supplied empirical formula; see [heat calculations](heat-calculations.md). Water flow and energy history are no longer used.

## Sources inspected

- [Home Assistant myUplink entity base](https://github.com/home-assistant/core/blob/dev/homeassistant/components/myuplink/entity.py): device identity and unique ID construction.
- [Home Assistant myUplink sensor implementation](https://github.com/home-assistant/core/blob/dev/homeassistant/components/myuplink/sensor.py): API parameter naming, parameter IDs and priority enum.
- [F750 register data, python-nibe](https://github.com/yozik04/nibe/blob/master/nibe/data/f750.csv): F750 database 8310, parameter IDs and descriptions (2020-06-24).

Browser tests use registry fixtures representing that source format, including renamed entities, disabled entities, another integration, multiple devices, the reported `sensor.vp_current_compressor_frequency` naming pattern with an unknown parameter ID, target/limit exclusions and ambiguous-name rejection. Responsive layout checks cover 375, 390 and 430 pixel portrait widths in Chromium; these are not on-device Safari tests. Actual discovery on the owner's F750 has not yet been verified.

Sensor locations and flow presentation: [manual-based schematic guide](schematic.md).
