# LG ThinQ Extended for Home Assistant

An independent, Apache-2.0 licensed development fork of Home Assistant's built-in LG ThinQ integration. The repository focuses first on refrigerators, ovens, washers, and dryers using **LG's official ThinQ Connect API** and an internal API client. It does not use the legacy WideQ API.

## Current state

This is a **development build**, not a release. The copied integration has been renamed to the `lg_thinq_extended` domain so Home Assistant will not replace its built-in `lg_thinq` files. User-initiated, redacted diagnostics show model capabilities. A [Windows ThinQ Connect probe](tools/README.md) collects GET responses and supports a separately confirmed control POST. [Five owner probe runs](OBSERVED_RUNS.md) inform authentication handling and state behavior. The owner reports working refrigerator and oven controls, but a WM6998HBA remote START began washing despite Dry being selected at the dial; its observed official profile has no writable Dry-only course field. Version 0.2.0 replaces the external SDK with direct HTTP and MQTT transports; see [migration details](DIRECT_CLIENT.md). See [UPSTREAM.md](UPSTREAM.md) for source provenance and [PLAN.md](PLAN.md) for phases and acceptance gates.

This remains a development build. Running both integrations against the same account may create duplicate devices and API traffic. The custom domain also means entities and automations from built-in `lg_thinq` will not migrate automatically. See [migration guidance](MIGRATION.md) and the [observed model support matrix](MODEL_SUPPORT.md).

<!-- ha-marketplace:exclude-start -->
## Installation

This integration needs Home Assistant 2026.12.0 or later. Install it from the Marketplace, which is built into Home Assistant since 2026.11 and replaces HACS:

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=trooperthorn&repository=ha_int_LGthinQ&category=integration)

The badge opens this repository in the Marketplace of your own Home Assistant. If the Marketplace does not know the repository yet, it offers to add it as a custom repository first, which needs a GitHub connection. Then install LG ThinQ Extended and add it under **Settings > Devices & services**. An integration with a config flow loads on its first install without a restart.
<!-- ha-marketplace:exclude-end -->

## Goals

- Expose all *documented, model-advertised* ThinQ Connect data and controls that are useful for the priority devices.
- Make read versus write capability visible per model; never present a control merely because another model supports it.
- Use explicit, validated Home Assistant controls for refrigerator and oven commands and washer/dryer operations.
- Cover the official API's device, event, push, client, route, and energy calls through the underlying library or integration lifecycle where appropriate. [API_COVERAGE.md](API_COVERAGE.md) records the current gaps.
- Keep device-profile and state diagnostics redacted before sharing them.

## Official references

- [ThinQ API](https://smartsolution.developer.lge.com/en/apiManage/thinq_connect)
- [Device profiles](https://smartsolution.developer.lge.com/en/apiManage/device_profile)
- [Home Assistant built-in LG ThinQ](https://www.home-assistant.io/integrations/lg_thinq)
- [ThinQ Connect Python SDK](https://github.com/thinq-connect/pythinqconnect)

LG's PAT documentation limits the token to personal, non-commercial use. Developers of additional services should review LG's stated consent terms before distribution or commercial use.

## Development

The source is under `custom_components/lg_thinq_extended`. The copied upstream code is preserved as a baseline, with domain and manifest metadata adjusted. [Initial runtime validation](RUNTIME_VALIDATION.md) records successful setup and reload on one owner's Home Assistant instance. User-initiated diagnostics include a capability summary from the existing per-device GETs and now query four additional account-level read-only endpoints; that newer change needs a runtime retest. Review diagnostics before sharing; device mapping debug logs can still include appliance metadata.

For a supervised appliance command trial, use the [live control POST checklist](CONTROL_TEST.md). Installation and diagnostics do not send control POSTs.

## Changing the token, country, or accepting new LG terms

The entry keeps its devices, entities and history through both of these flows; only the token, country and the hash used as the entry's unique ID change. The MQTT client ID is kept so LG still sees one client registration.

- **Reauthenticate** starts on its own when LG rejects the token (codes 1103, 1218, 1302) or reports unaccepted service terms (1304). If the LG ThinQ app shows new terms, accept them there, then submit the form empty to retry the saved token. If LG still refuses it, create a new [Personal Access Token](https://connect-pat.lgthinq.com) with the same LG account and enter that.
- **Reconfigure**, from the entry's menu under Settings > Devices & services, changes the token or country at any time. Leave the token empty to keep the saved one.

Both flows check the new token against the appliances already registered to the entry and refuse a token that reaches none of them, because a token for a different LG account would orphan every entity. Add a second account as a separate entry instead.

## When appliances show as unavailable

`NOT_CONNECTED_DEVICE (1222)` means LG's cloud has no session with the appliance, so it cannot report state; the integration marks it unavailable and logs one info line. Many washers, dryers and ovens leave LG's cloud when switched off, so for them this is routine. For refrigerators, kimchi refrigerators and wine cellars, which should stay online, the integration also raises a repair issue. It clears when the appliance reports again, and that first report triggers a full state fetch so every entity recovers.

If several appliances drop at the same time, check DNS filtering on the network they use. Host lists that block LG names under `lgthinq.com` (the StevenBlack hosts list includes `aic-common.lgthinq.com` and `common.iot.aic.lgthinq.com`) can cut appliances off from LG's cloud while Home Assistant's own API calls keep working. Allow those names in the filter, then power-cycle the appliance or wait for it to reconnect.


## Home Assistant insights and scripting (0.3.0)

See [Automation and insights](AUTOMATION_AND_INSIGHTS.md) for historical energy, maintenance, command outcomes, inventory lifecycle, conditional MAC/UniFi linking, and all response actions. Optional [HA package examples](examples/lg_insights_package.yaml) include device-selector scripts and passive notifications. Device onboarding/removal remains in LG ThinQ.
