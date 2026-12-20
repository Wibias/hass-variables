# Changelog

## 3.6.0

### Upgrading from 3.5.18

Home Assistant 2026.6.0 remains the minimum supported version.

**Binary sensors keep their existing states.** Automations and templates can continue to check for `on`, `off` and `unknown`. The English controls now display **On**, **Off** and **Unknown**. The update action also accepts YAML booleans.

| `variable.update_binary_sensor` input | Home Assistant state |
| --- | --- |
| `true` or `"true"` | `on` |
| `false` or `"false"` | `off` |
| `"none"` or `"None"` | `unknown` |

**Check manually pinned trackers once after upgrading.** Older saved states do not distinguish GPS matches from manual zone selections. The first restore keeps configured zones. Otherwise, a match between saved zones and the zones at the saved coordinates resumes GPS tracking. A different selection stays pinned. If a manual selection matched GPS exactly, select the zone again to keep it pinned. If zone boundaries changed and an old GPS result stays pinned, choose **Clear manual zones and use GPS**. Future restores remember how the zones were selected.

### Added

- Remove individual custom attributes with `remove_attributes` in `update_sensor`, `update_binary_sensor`, `toggle_binary_sensor` and `update_device_tracker`. Supply one exact top-level key or a list. Removal runs after updates and ignores missing keys. See the [automation example](README.md#updating-custom-attributes).
- Select multiple zones in the tracker action. Existing YAML lists of zone entity IDs still work. Manual zones take priority over GPS.
- German translations cover setup, settings, live edits and all eight actions. English and Slovak forms also use shorter labels and translated choices.

### Changed

- Configuration dialogs distinguish live changes from initial values and restart settings. Live edits wait for the action to complete. When validation fails, the form keeps the input and unit for correction.
- The live attribute editor shows custom attributes separately from Home Assistant's display and position fields. It hides `tracking_type` when Core supplies it as a system attribute.
- Legacy sensor actions wait for the forwarded update and preserve the original Home Assistant context.

### Fixed

- A malformed attribute path preserves the previous attributes and icon, even with `replace_attributes: true`. Independent valid state or position changes still apply. Clearing the last custom attribute now survives a reload.
- Editing a tracker's position or restarting Home Assistant no longer turns an automatic GPS match into a manual zone override. Zero coordinates and battery levels are preserved.
- Sensor edits use the native value and unit even when the dashboard converts them. Setup and settings now handle dates, timestamps, explicit UTC offsets, units and currency consistently. Sensor IDs and names such as `none` survive setup.
- Incrementing and decrementing integer strings above 2⁵³ preserves integer precision. Invalid sensor values leave the icon unchanged.
- Failed settings or YAML reloads restore the previous entry data and options before retrying. When two dialogs save the same variable, the second save waits until the first has finished or rolled back.
- Older binary sensors with an unset value or device class now show the matching choices when you open settings. Editing a missing device reports an error without overwriting its settings.

### Performance

- State-only updates and unrelated attribute changes reuse existing history. Nested edits copy the containers along the changed paths once per update and preserve previously published states.
- Saving a sensor's settings triggered one reload instead of four in the local test. Startup triggered no extra reload. Creating a device reloads only linked variables.

The local benchmark compared 3.5.18 with the new implementation on Home Assistant 2026.12.2 using a synthetic `history` attribute with 200 entries. Each row reports median thread CPU time per completed action across 44 batches per version, including result checks.

| Action | 3.5.18 | 3.6.0 | CPU time saved |
| --- | ---: | ---: | ---: |
| Set a sensor value | 1,159 µs | 35 µs | 97.0% |
| Set a sensor value and one attribute | 1,827 µs | 42 µs | 97.7% |
| Toggle a binary sensor | 1,211 µs | 33 µs | 97.3% |
| Set a binary state and one attribute | 1,863 µs | 54 µs | 97.1% |
| Update a tracker's battery level | 1,290 µs | 57 µs | 95.6% |
| Edit one history entry | 1,886 µs | 59 µs | 96.9% |
| Edit 20 history entries in one action | 2,090 µs | 254 µs | 87.8% |

These measurements cover individual actions. Gains were smaller and more variable with an empty history. Overall Home Assistant CPU usage depends on the workload.
