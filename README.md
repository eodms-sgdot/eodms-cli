EODMS Command-line Interface (EODMS-CLI)
============================

## Overview

The **EODMS-CLI** is used to search, process and download imagery from the EODMS using API interfaces.

## How eodms-py and eodms-cli Fit Together

`eodms-cli` lets you search, process, and download EODMS imagery by running commands. You can use it without knowing Python or using `eodms-py` directly. It includes guided steps and clear messages, and can also handle simple repeatable tasks.

`eodms-py` is for people building Python programs that repeat EODMS tasks or connect EODMS to other tools. The CLI uses it for some of its work, but the CLI also handles the parts meant for people, such as prompts, confirmations, local settings, and output.

Some tasks are kept in the CLI because they are occasional or call for human judgment. NAPL orders can trigger email notifications, and profile changes are usually made only once in a while.

### A Note for Developers

When the CLI uses `eodms-py`, the CLI chooses the messages people see and turns package errors into command-line errors. The CLI handles errors separately for tasks that call their services directly.

Service failures identify the handling context in CLI output: `eodms-py/search`,
`eodms-py/processes`, `download`, or `eodms-cli`. Wrapped library exceptions use the
same context label in logs. For example, a failed process listing reports
`Service error [eodms-py/processes]: ...`.

`eodms-py` does not take over your application's logging by default. If you set up logging for your application, you can include messages from `eodms-py`; its optional logging helpers can set up package logging when you choose to use them.

## Requirements

### Python

The intended Python version range is **3.10 through 3.14**. Compatibility has not yet been verified across every version in this range.

### Python Packages

| Package Name    | Use                                                       | URL                                         |
|-----------------|-----------------------------------------------------------|---------------------------------------------|
| eodms-py        | The EODMS Python package.                                 | https://github.com/eodms-sgdot/eodms-py     |
| py-eodms-rapi   | The EODMS RAPI Python package.                            | https://github.com/eodms-sgdot/py-eodms-rapi|
| Requests        | Used to access the RAPI URL.                              | https://pypi.org/project/requests/          |
| dateparser      | Used to parse a date like "24 hours".                     | https://pypi.org/project/dateparser/        |
| geomet          | Used to import WKT geometry text.                         | https://pypi.org/project/geomet/            |
| click           | Used for the command-line input.                          | https://pypi.org/project/click/             |
| fiona           | Used for vector geospatial file I/O (e.g., shapefiles).   | https://pypi.org/project/Fiona/             |
| shapely         | Used to determine the percentage of overlap with the AOI. | https://pypi.org/project/Shapely/           |
| python-dateutil | Used to parse dates.                                      | https://pypi.org/project/python-dateutil/   |
| tqdm            | Used to access the RAPI and download files.               | https://pypi.org/project/tqdm/              |
| numpy           | Used to close polygons.                                   | https://pypi.org/project/numpy/             |
| packaging       | Used for dependency/version comparisons.                  | https://pypi.org/project/packaging/         |
| colorama        | Used for cross-platform colored terminal output.          | https://pypi.org/project/colorama/          |

## Setup

1. Clone the repository:
	
	```bash
	> git clone https://github.com/eodms-sgdot/eodms-cli.git
	```
	
2. Install required packages:

	```bash
	> cd eodms-cli
	> pip install -r requirements.txt --upgrade
	```
	
3. Run the CLI using Python

	```bash
    > python eodms_cli.py --help
	```
	
NOTE: Depending on your installation of Python, you may have to run ```python3 eodms_cli.py --help```.

### Interactive Prompt Script

This repository also ships with **eodms_prompt.py** (formerly `eodms_cli`), the interactive prompt-oriented workflow that supports legacy search, order and download flows alongside SAR Toolbox submission helpers.

Show the prompt script help:

```bash
> python eodms_prompt.py --help
```

Run the prompt interactively and answer questions at each step:

```bash
> python eodms_prompt.py
```

Supported prompt process values for `--process` / `-r` are:

- `full`: Search and optionally order/download imagery.
- `order_csv`: Order/download using a CSV exported from the EODMS UI.
- `uuid`: Order/download one or more items by UUID using `--collection`.
- `download_restored_items`: Download requests that were previously in `ItemsRestoring`.
- `order_st`: Submit a SAR Toolbox order from a JSON request file.
- `download_available`: Download SAR Toolbox items that are ready with `AVAILABLE_FOR_DOWNLOAD`.

For interactive `order_st` input, enter a single Order Key or Record ID, or
separate multiple values with `|`. Prefix the values with `CollectionID:`,
provide `--collection` / `-c`, or select a collection when prompted. Exactly
one collection is required. For example, with `-c RCMImageProducts`, enter
`RCM2_OK1373330_PK1530425_1_16M12_20210326_111202_HH_HV_GRD` directly.
In `--silent` mode, include the collection prefix or supply `--collection`.
Order-key lookups first query STAC using `order_key`, then use the returned
acquisition timestamps to time-bound the RAPI lookup for the legacy record IDs
required by SAR Toolbox. Start/end timestamps are used when available; a lone
timestamp defines a one-day window, matching the UUID-to-record workflow.
Missing or invalid timestamps stop the lookup rather than trigger an unbounded
RAPI search. The configured `RAPI.max_results` limit applies (1,000 by default).

For `order_st`, use `--no-submit` (also `--no_order` / `-nord`) to generate and
save the JSON request without submitting an order or starting downloads. Enter
the desired JSON path at the save prompt. In interactive mode, a saved or loaded
request also prompts for submission confirmation; the default is **No**.
Silent runs do not prompt and still submit unless `--no-submit` is supplied.
The final re-run command references the saved/loaded JSON and preserves your
submission decision. Without saved JSON, an exact replay command is unavailable
and a warning is shown instead.
For example, to inspect an existing request without submitting:

```bash
> python eodms_prompt.py -r order_st -st my.json --no-submit --silent
```

For non-interactive runs, combine the needed arguments with `--silent`.

Use `--env prod` or `--env staging` to select the environment for search,
authentication, ordering and downloads. Staging requires the
`EODMS_STAGING_DOMAIN` environment variable. Production is the default even
when that variable is set. The generated re-run command includes the selected
environment.

For prompt searches, `-f` accepts comma-separated collection-prefixed
predicates. Separate alternative values for a field with `|`; alternatives
are ORed, while different predicates are ANDed. For example:

```powershell
py eodms_prompt.py --collections RCMImageProducts -r full -f "RCMImageProducts.beam_mnemonic=16M5|16M6,RCMImageProducts.sar:polarizations=HH HV|HH HV VH VV" --silent
```

Use the collection's advertised STAC queryable names and include an explicit
`product:type` predicate when restricting product types. Invalid legacy
filters stop the search instead of being silently omitted.

Order a known UUID from a collection:

```bash
> python eodms_prompt.py -r uuid -c RCMImageProducts --uuid 342ea023-5a9d-5157-b494-e24ec7a3b014 -u %EODMS_USER% -p %EODMS_PASSWORD% --silent
```

Submit a SAR Toolbox request using a JSON file:

```bash
> python eodms_prompt.py -r order_st -st test\st_ard.json -u %EODMS_USER% -p %EODMS_PASSWORD% --silent
```

Download all SAR Toolbox items that are ready:

```bash
> python eodms_prompt.py -r download_available -u %EODMS_USER% -p %EODMS_PASSWORD% --silent
```
	
## Configuration

Configuration for the CLI can be found in the **config.ini** file in the home folder under ".eodms".

Configuration options can be changed by running ```python eodms_cli.py configure```.

In the config file, you can: 

- Store credentials **(these must be entered using the script)**
- Set the paths for downloading images, saving results files and storing log file(s).
- Set the timeout interval for querying and ordering
- Set the minimum dates for keeping downloaded images and results files

For more in-depth information on the configuration file, see the example template in [config.ini](config.ini).

## Beta User Profile API

> **⚠️ Note:** User commands are not yet available in production and are still in beta testing.

The beta user profile API endpoints are:

```text
POST https://<eodms-host>/aaa/v1/users                    (create account)
GET  https://<eodms-host>/aaa/v1/users/USERNAME           (get profile)
PATCH https://<eodms-host>/aaa/v1/users/USERNAME          (update authenticated profile)
```

Replace `<eodms-host>` with the host for the EODMS environment and `USERNAME` with the account username.

### Create Account

Use `user create` to register a new EODMS account:

```bash
python eodms_cli.py user create \
  -u USERNAME \
  -p PASSWORD \
  --given-name "First Name" \
  --surname "Last Name" \
  --email user@example.com \
  --env staging
```

**Required options:**
- `-u, --username`: Account username (letters, numbers, dots, underscores, hyphens)
- `-p, --password`: Account password (minimum 15 characters)
- `--given-name`: First name
- `--surname`: Last name
- `--email`: Email address

**Optional options:**
- `--address`: Main address as JSON object with `@type="main"` (see address format below)
- `--shipping-address`: Shipping address with `@type="shipping"`
- `--billing-address`: Billing address with `@type="billing"`
- `--language`: Preferred language: `English` or `French` (default: English)
- `--env`: Target environment: `prod` or `staging` (default: prod)

**Address format:** Each address is a JSON object with these fields (all required for creation):
- `@type`: One of `main`, `shipping`, `billing` (required for creation)
- `street-address`: Street address
- `city`: City
- `province`: Province/state
- `country`: Country
- `postal-code`: Postal code

**Example with address:**

```bash
python eodms_cli.py user create \
  -u "john_doe" \
  -p "SecurePassword12345" \
  --given-name "John" \
  --surname "Doe" \
  --email "john.doe@example.com" \
  --address '{"@type":"main","street-address":"123 Main St","city":"Ottawa","province":"Ontario","country":"Canada","postal-code":"K1A 0Y7"}' \
  --env staging
```

After successful account creation, check your email to verify your account.

### Get Profile

The CLI provides `user create` to register an account, `user get` to retrieve the profile, `user update` to apply profile changes, and `user change-password` to change the account password. Authentication uses the credentials configured for the CLI or supplied with `--username` and `--password`. The environment can be selected with `--env`.

User commands default to production. Use `--env staging` to route both AAA authentication and profile requests to `https://www-staging-eodms.aws.nrcan-rncan.cloud`; user commands ignore `EODMS_STAGING_DOMAIN` for routing.

```bash
py eodms_cli.py user get --username USERNAME --env prod --output wm.json
py eodms_cli.py user update --email new@example.com --username USERNAME --env prod
py eodms_cli.py user update --payload-file profile-update.json --username USERNAME --env prod
py eodms_cli.py user change-password --username USERNAME --env prod
```

Use `--email`, `--surname`, and `--given-name` to PATCH only the specified fields. For addresses or preferred language, use `--payload-file`; language must be `English` or `French`. The two input styles cannot be mixed. A full profile file saved by `user get` is accepted, but will PATCH every supported non-null field in it, so field options or a partial file are preferable when changing only selected values. Use `--payload-file -` to read JSON from standard input. Passwords are not accepted in profile update inputs.

The password command prompts for the new password twice without displaying it. EODMS requires passwords to be at least 15 characters long. After a successful change, the command updates the local configured password when the changed account matches the configured username.

#### Update Addresses

Use `address`, `shipping_address`, or `billing_address` for the main, shipping, or billing address; include only the addresses you want to change, provide all five fields, and omit `@type`.

```json
{
  "address": {
    "street-address": "999 Updated Street",
    "city": "Vancouver",
    "province": "British Columbia",
    "country": "Canada",
    "postal-code": "V6B 4X8"
  },
  "shipping_address": {
    "street-address": "888 Delivery Rd",
    "city": "Seattle",
    "province": "Washington",
    "country": "United States",
    "postal-code": "98101"
  },
  "billing_address": {
    "street-address": "777 Invoice Ave",
    "city": "Portland",
    "province": "Oregon",
    "country": "United States",
    "postal-code": "97201"
  }
}
```

Save the payload as `profile-update.json` and run `py eodms_cli.py user update --payload-file profile-update.json`.

#### Update Other Profile Fields

```json
{"email": "joe.public@faker.pizza"}
```

```json
{"surname": "pub2"}
```

```json
{"given_name": "New given name"}
```

Change the account password with `user change-password` rather than adding it to a JSON file.

### Account Creation Logging and Error Handling

The `user create` command logs detailed request/response information to `log/eodms_cli.log`, including:
- HTTP request URL and headers
- HTTP response status and headers
- API Request-ID (for tracing duplicate processing issues)
- Environment proxy settings (if configured)
- Retry-After timing for rate-limited requests

This is useful for debugging issues. Each `user create` invocation should produce exactly one log entry for the POST request and one for the response.

**Common Errors:**

| Error | Cause | Solution |
|-------|-------|----------|
| `username exists` | Username already registered | Choose a different username |
| `password is too short` | Password less than 15 characters | Use a longer password |
| `429 Too Many Requests` | Rate limit exceeded | Wait for the time shown in error message |
| `400 Bad Request` (no specific error) | Invalid data format | Check parameter values and formats |

The CLI will display the specific error from the API (e.g., "username exists" or "password is too short") so you know exactly what to fix.

## Updating

To update eodms-cli and its dependencies, follow these steps:

1. Pull from the most recent Github repository

	```bash
	> cd eodms-cli  # your eodms-cli repository file location
	> git pull origin main
	```

2. Install or upgrade required dependencies:

	```bash
	> cd eodms-cli
  > pip install -r requirements.txt --upgrade
	```
	
3. Run the CLI using Python

	```bash
    > python eodms_cli.py --help
	```

## End-to-end Example

### List Commands

```
> python eodms_cli.py --help                             

Usage: eodms_cli.py [OPTIONS] COMMAND [ARGS]...

  Search, process, order, and download EODMS imagery; configure credentials and manage user profiles.

Options:
  -h, --help  Show this message and exit.

Commands:
  search    STAC geotemporal/queryables and GeoJSON output.
  process   Processing Service for RADARDAT data; Level-1, SAR Toolbox,...
  download  Data Delivery Service (DDS) Bulk downloads
  napl      Inspect NAPL order options and submit NAPL orders.
```

### Search

Listing available collections...

```bash
> python eodms_cli.py search --list

Using unauthenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
Found 10 collection(s):
- Radarsat-1-L1-COG
- Sentinel-1
- Radarsat-2_Tropical_Forest_Products
- RCMImageProducts
- rcm-ard: RADARSAT Constellation Mission, CEOS-ARD
- Radarsat-1-FRED
- SGBAirPhotos
- NAPL
- Sentinel-2
- Radarsat-1-Raw
```

Login w/ authorized account to see restricted collections...

```bash
> python eodms_cli.py search --list -u %EODMS_USER% -p %EODMS_PASSWORD%

[ eodms_aaa ] Current Refresh Token has expired. Getting new Tokens...
[ eodms_aaa ] Successfully logged in using AAA API
[ eodms_aaa ] Updating Access Token...
[ eodms_aaa ] Updating Refresh Token...
[ eodms_aaa ] Updating Access Expiration as 2026-05-21 16:35:45.715067...
[ eodms_aaa ] Updating Refresh Expiration as 2026-05-21 17:24:45.715067...
Using authenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
Found 20 collection(s):
- Radarsat-1-L1-COG
- Sentinel-1
- Radarsat-2_Tropical_Forest_Products
- RCMImageProducts
- rcm-ard: RADARSAT Constellation Mission, CEOS-ARD
- ALOS-2
- WorldView-4
- Radarsat-1-FRED
- PlanetScope
- SGBAirPhotos
- WorldView-2
- RapidEye
- Radarsat2
- NAPL
- WorldView-1
- WorldView-3
- Sentinel-2
- Radarsat-1-Raw
- Pleiades
- GeoEye-1
```

Grab 20 results from the rcm-ard collection...

Without `--limit`, searches process the requested date range in date windows and follow STAC pagination until all results are collected. The default window is one day; use `--window-days` to choose a larger window (for example, `--window-days 30` for monthly requests when searching across multiple years). The CLI does not request a page size; the server controls page size. Results repeated at date boundaries are deduplicated. Use `--limit` to cap the total number of results.

#### Live search smoke test

Run `py test\search_smoke.py` to discover all anonymously accessible collections
and their queryables, then exercise type-appropriate CQL2 operators through
`search`. This sends many live requests and may take a long time. Add
`--authenticated` to use configured credentials, `--env staging` to select
staging, or `--collection NAPL` (repeatable) to restrict a run. Use
`--skip-collections "Radarsat-1-FRED"` to exclude a collection; supply
comma-separated IDs or repeat the option to exclude multiple collections.
Use `--sample-size` to increase the number of items inspected for usable values.

The test reports each operation as PASS, FAIL, WARN, or SKIP. HTTP 4xx and 5xx
responses, malformed sampled timestamps, and items outside advertised temporal
boundaries are failures; other issues, including unexpected results and network
errors without an HTTP response, are warnings.
Only failures cause a nonzero test-result exit code; warning-only runs, including runs with no accessible
collections, exit successfully. Argument and summary-write errors still exit
nonzero. In a terminal, PASS is green, FAIL red, WARN magenta, and SKIP yellow.
Set `NO_COLOR=1` to disable colors. It checks that filters expected to match a
sampled item return results; where `id` is advertised it also restricts results
to that sample. Without that restriction, another matching item can satisfy the
check. Some spatial operators only check that the request is accepted, as
reported in their output.
Missing samples and unsupported queryable types are skipped. Pagination passes
only when an item from a subsequent page is returned; increase
`--pagination-limit` if necessary. A single-page response is reported as a
skip, not a pass. Multi-collection search is currently unsupported by this CLI
and is reported as a skip.

For queryables with advertised enum values, filter literals use only those
values. Other string queryables use observed values rather than fabricated
strings, since some collections omit enum metadata. Operators requiring an
unavailable alternative are skipped. `BETWEEN` is tested only for numeric
queryables. Ordering comparisons (`<`, `<=`, `>`, `>=`) are skipped for text
strings but tested for numbers and dates. Known unsupported operators and collection/queryable/operator
combinations are reported as skips without sending a request. `A_EQUALS`,
`A_CONTAINS` and `A_OVERLAPS` are skipped for all collections, as are `IS NULL`
and `IS NOT NULL` checks on `geometry`.
The `end_datetime` queryable is skipped for all collections.

For each collection, the smoke test checks sampled item timestamps and searches
for an item before the advertised start and after the advertised end using the
top-level STAC `datetime` parameter, not the `end_datetime` queryable. Open
endpoints are warnings; items outside the extent are failures. Each boundary
search requests at most one item and does not rely on catalog sorting.

Failed and warning search checks include the last request URL, with credentials
and sensitive query parameters redacted. A URL may be unavailable if no request
was captured. Sample searches use GET so their URLs include the search parameters.
Each run also writes a summary with counts and all results grouped
by status to
`search_smoke_summary.log` in the current directory, replacing any previous
summary. Use `--output` for that default, or `--output PATH` to choose another
file. A summary is written even if catalog discovery fails.
Press Ctrl+C to stop the entire test; an interrupted run does not overwrite
the previous summary.

```bash
> python eodms_cli.py search -c rcm-ard -l 20 -o rcm.geojson

Using unauthenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
Searching up to limit of 20...
https://eodms-sgdot.nrcan-rncan.gc.ca/search/collections/rcm-ard/items?limit=20
Page 1 (MjAyNS0wMy0wNFQyMzowMDoxOS4zNTJa): (20 collected so far)
Found 20 items (limited to 20)
Found 20 item(s).
Saved 20 item(s) to rcm.geojson
```

Use `--trim` to filter result attributes locally, including attributes that
are not advertised as catalog queryables. It accepts CQL2-style comparisons
(`=`, `<>`, `<`, `<=`, `>`, `>=`), `AND`, `OR`, and parentheses. Quote
strings with single quotes (escape an apostrophe by doubling it). Values may
also be numbers, booleans, ISO dates or timestamps, `DATE('YYYY-MM-DD')`, or
`TIMESTAMP('...')`. Unqualified attribute names refer to feature properties,
then top-level feature fields. Missing or null attributes do not match.
Datetime values without a timezone are treated as UTC.

For a new search, `--filter` applies on the server and `--trim` applies after
the results are fetched; `--limit` limits the fetched results, not the number
remaining after trimming:

```powershell
py eodms_cli.py search -c rcm-ard --anonymous -l 1000 --trim "created > 2026-11-01" -o trimmed.geojson
```

To trim an existing FeatureCollection without contacting the catalog, supply
its GeoJSON path as `--input` and a different output path:

```powershell
py eodms_cli.py search --input rcm-ard_jun01_dec21.geojson --trim "created > DATE('2026-11-01')" --output trimmed.geojson
```

Local GeoJSON trimming loads the entire file into memory. Unsupported
expressions and incompatible attribute types produce an error rather than
silently filtering results.

Take a look...

```json
> cat rcm.geojson

...
        "rl_thumbnail": {
          "href": "https://rcm-ceos-ard.s3.ca-central-1.amazonaws.com/MLC/2025/03/04/RCM3_OK3308170_PK3507604_1_SC30MCPC_20250304_230019_CH_CV_MLC/RCM3_OK3308170_PK3507604_1_SC30MCPC_20250304_230019_RL_quickLook.tif",
          "title": "Backscatter RL Polarization Quicklook",
          "description": null,
          "type": "image/tiff; application=geotiff",
          "roles": null
        },
        "rrrl": {
          "href": "https://rcm-ceos-ard.s3.ca-central-1.amazonaws.com/MLC/2025/03/04/RCM3_OK3308170_PK3507604_1_SC30MCPC_20250304_230019_CH_CV_MLC/RCM3_OK3308170_PK3507604_1_SC30MCPC_20250304_230019_RRRL.tif",
          "title": "Normalized Polarimetric Radar Covariance Matrix (CovMat)",
          "description": null,
          "type": "image/tiff; application=geotiff; profile=cloud-optimized",
          "roles": [
            "data",
            "covmat"
          ]
        }
      },
      "bbox": [
        -78.067174,
        44.281466,
        -76.312189,
        45.112074
      ]
    }
  ]
}
```

Refine the search. Supply some geotemporal criteria...

```bash
> python eodms_cli.py search -c Sentinel-1 -d "2026-05-01/2026-05-20" --aoi test/ottawa.geojson -o may-ottawa.geojson

Loaded 1 polygon(s) from AOI file
Using unauthenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
Searching AOI geometry: Ottawa, ON, CA
Searching up to limit of 1000...
https://eodms-sgdot.nrcan-rncan.gc.ca/search/collections/Sentinel-1/items?limit=1000&datetime=2026-05-01T00:00:00Z/2026-05-20T23:59:59Z&filter=S_INTERSECTS(geometry,+POLYGON+((-75.9+45.2,+-75.5+45.2,+-75.5+45.5,+-75.9+45.5,+-75.9+45.2)))&filter-lang=cql2-text
Page 1 (MjAyNi0wNS0yMFQyMjo1MToyNi43MDFa): (10 collected so far)
Detected repeated page token during pagination; stopping to avoid an infinite loop.
Found 10 items (limited to 1000)
Found 10 item(s).
Saved 10 item(s) to may-ottawa.geojson
```

### NAPL Orders

Fetch the option values required by the NAPL order service:

```bash
> python eodms_cli.py napl options
```

Submit eligible NAPL UUIDs with the values returned by `napl options`:

```bash
> python eodms_cli.py napl order --uuid <item-uuid> --media-type Digital --file-format Tiff --image-resolution 800 -u %EODMS_USER% -p %EODMS_PASSWORD%
```

Add `--quantity 2` to request two units for each UUID line (default 1). Repeat `--uuid` or use comma-separated UUIDs to add lines; repeated UUIDs are preserved, not deduplicated. Quantities must be positive integers and count toward the service's hourly limit. Orders contain at most 100 lines.

Media controls which fields are accepted: `Digital` requires `--file-format Jpeg|Tiff` and `--image-resolution`; `PaperPrint` requires `--file-format ContactPrint|Enlargement` but must omit `--image-resolution`. Other advertised media, such as `Diapositive`, must omit both flags. The same rules apply to `options.file_format` and `options.image_resolution` in item files: omit inapplicable keys rather than sending null values. Use `napl options` to inspect `media_type_options` and the available resolutions. `Enlargement` is singular.

Other supported media include `Mosaic`, `ContactTransparency`, `Uncorrected`, and `TransparencyEnlargement`. Use the API identifiers without spaces on the command line; all omit both format and resolution flags.

Use `--flight-line-index-map PDF` or `--flight-line-index-map Paper` to request a Flight Line Index Map for each UUID line. Omit the flag when not requested; no format is assumed. In an `--items-file` order, set `options.flight_line_index_map` independently on each line using the exact value `PDF` or `Paper`. Invalid values are rejected before authentication or submission. Do not combine the shared flag with `--items-file`.

For different quantities or options on individual lines, use `--items-file order.json` instead of the UUID and shared option flags:

```json
{
  "items": [
    {"unique_identifier": "<item-uuid>", "quantity": 2, "options": {"media_type": "Digital", "file_format": "Tiff", "image_resolution": 800, "flight_line_index_map": "PDF"}},
    {"unique_identifier": "<item-uuid>", "quantity": 1, "options": {"media_type": "Digital", "file_format": "Jpeg", "image_resolution": 300, "flight_line_index_map": "Paper"}}
  ]
}
```

```bat
py eodms_cli.py napl order --items-file order.json
```

The confirmation prompt shows line and unit totals. Successful responses display the readable integer `order_number` as `Order ID`, with a backend UUID fallback for older services. The full JSON response retains both identifiers when available.

Use the option values exactly as returned by `napl options` (`media_type` and `file_format` are text; `image_resolution` is dpi). The command requests confirmation before submission; `--yes` skips that prompt. It obtains an AAA access token through `eodms-py` and resolves the service host from the same `--env` setting used by AAA, DDS, and Processing. The NAPL route is relative to that host at `/napl/v1`; production is the default. Use `--env staging` for staging, which routes notifications to the configured test mailbox. `--idempotency-key` can be supplied to safely retry the same request.
```

Tighten by collection-specifics. What are the queryables?

```bash
> python eodms_cli.py search -c RCMImageProducts --queryables

Using unauthenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
      * pixel_data_type (string) e.g. pixel_data_type = 'Floating-Point' | constraints: enum=[Floating-Point, Integer]
      * beam_mnemonic (string) e.g. beam_mnemonic = 'example' | constraints: pattern=\w{2,13}
      * orbit_direction (string) e.g. orbit_direction = 'Ascending' | constraints: enum=[Ascending, Descending]
      * datetime (string) e.g. datetime >= DATE('2019-06-29')
      * order_key (string) e.g. order_key = 'example'
      * stop_datetime (string) e.g. stop_datetime >= DATE('2019-06-29')
      * relative_orbit (integer) e.g. relative_orbit = 1 | constraints: min=1 max=179
      * product:type (string) e.g. product:type = 'GCC' | constraints: enum=[GCC, GCD, GRC, GRD, MLC, ...]
      * geometry (geometry-any) e.g. S_INTERSECTS(geometry, POLYGON((-100 45, -95 45, -95 50, -100 50, -100 45)))
      * sample_type (string) e.g. sample_type = 'Complex' | constraints: enum=[Complex, Magnitude Detected, Mixed]
      * applied_lut (string) e.g. applied_lut = 'example'
      * polarization (string) e.g. polarization = 'CH CV' | constraints: enum=[CH CV, HH, HH HV, HH HV VH VV, HH VV, ...]
```

For row-based searches, `--input` accepts CSV or TSV files whose headers exactly match the collection's queryable names. Each non-empty cell becomes an equality condition, and conditions in a row are combined with `AND`. A returned item must have a non-empty `order_key` to count as a match; items without one are ignored. The original row is retained and enriched with qualifying item details. Order-key-only input continues to use the batched order-key search.

```csv
rollNumber,photoNumber,order_key,productFormat
A15492,0033,A15492_033,TIFF
```

```bash
python eodms_cli.py search --input photos.csv --collection NAPL --output matches.csv
```

Use `--chunk-size` to set how many input rows are processed at a time. If
omitted, the command uses `Search.input_chunk_size` from `config.ini`.

```bash
python eodms_cli.py search --input photos.csv --chunk-size 25 --collection NAPL --output matches.csv
```

To retry a previous CSV/TSV result, use `--retry-unmatched`. Only rows with
empty `uuids` are searched; existing matches and row order are retained. The
command reports each newly matched row and a summary. Use CSV or TSV output
to retain rows that still have no matches. Results created before the
`order_key` requirement may contain UUIDs for items without an order key;
rerun those files without `--retry-unmatched` to recheck every row.

```bash
py eodms_cli.py search --input matches.csv --retry-unmatched --collection NAPL --output retried.csv
```

How about some high-res 5-metre...

```bash
> python eodms_cli.py search -u %EODMS_USER% -p %EODMS_PASSWORD% -c RCMImageProducts -d "2025-03-01/2026-05-20" --aoi test/ottawa.geojson -f "beam_mnemonic LIKE '5M%'" -o test/rcm_5m.geojson

Loaded 1 polygon(s) from AOI file
Using authenticated catalog: https://www.eodms-sgdot.nrcan-rncan.gc.ca/search
Searching AOI geometry: Ottawa, ON, CA
Searching up to limit of 1000...
https://eodms-sgdot.nrcan-rncan.gc.ca/search/collections/RCMImageProducts/items?limit=1000&datetime=2025-01-01T00:00:00Z/2026-05-20T23:59:59Z&filter=(beam_mnemonic+LIKE+'3M%')+AND+S_INTERSECTS(geometry,+POLYGON+((-75.9+45.2,+-75.5+45.2,+-75.5+45.5,+-75.9+45.5,+-75.9+45.2)))&filter-lang=cql2-text
Page 1 (MjAyNS0wMi0yMFQxMTowNDoyNy42OTVa): (15 collected so far)
Found 15 items (limited to 1000)
Found 15 item(s).
```

Ok, `342ea023-5a9d-5157-b494-e24ec7a3b014 (RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH_HV_GRD)` looks good.

### Download

Let us download this (level-1) image

```bash
> python eodms_cli.py download -c RCMImageProducts --uuid 342ea023-5a9d-5157-b494-e24ec7a3b014 -u %EODMS_USER% -p %EODMS_PASSWORD%      

Downloading UUID: 342ea023-5a9d-5157-b494-e24ec7a3b014
[ eodms_logger ] RCMImageProducts/342ea023-5a9d-5157-b494-e24ec7a3b014 is being prepared; currentstatus is Queued.
Item has no download URL: collection=RCMImageProducts, uuid=342ea023-5a9d-5157-b494-e24ec7a3b014
```

Ok, its `Queued`. Wait 30s... try again:

```
> python eodms_cli.py download -c RCMImageProducts --uuid 342ea023-5a9d-5157-b494-e24ec7a3b014 -u %EODMS_USER% -p %EODMS_PASSWORD%     

Downloading UUID: 342ea023-5a9d-5157-b494-e24ec7a3b014
[ eodms_logger ] Successfully got item RCMImageProducts/342ea023-5a9d-5157-b494-e24ec7a3b014
[ eodms_logger ] Downloading image to .\RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH_HV_GRD.zip...
```

There it goes!

### Process

Now pre-process this scene. What processes are available?

```bash
> python eodms_cli.py process --list_processes                                           

[ eodms_processes ] Successfully listed available processes

### EODMS Processing Service.

Radarsat1CEOSL0RAW (v0.0.1): Generate a Radarsat-1 CEOS L0 RAW product
Radarsat1GAMMAL1SLC (v0.0.1): Generate a Radarsat-1 L1 product in GAMMA SLC format - Maximum of 2 frames per process request - Use 'start_time' and 'stop_time' to limit the frames processed
Echo (v0.0.1): N/A
Radarsat1CEOSL1SLC (v0.0.1): Generate Radarsat-1 L1 product in CEOS SLC (16-bit) - Maximum of 2 frames per process request - Use 'start_time' and 'stop_time' to limit the frames processed

### EODMS SAR Toolbox

SAR_Toolbox (vX.X): Filters, Ortho-rectification and mosaic Radiometry, Polarimetry, Interferometry, Analysis Ready Data. Support for RADARSAT-2, RCMImageProducts.
```

#### Processor: RADARSAT-1 Level 1

```bash
py eodms_cli.py process -pi Radarsat1CEOSL1SLC --inputs_json test\radarsat1_input.json -u %EODMS_USER% -p %EODMS_PASSWORD% --submit
```

This submits a processing request; edit radarsat1_input.json to set the scene UUID and time range you need.

#### Processor: RCM/RADARSAT-2 CEOS ARD

At the moment `SAR_Toolbox` and `Processing Service` have separate submission structures (they will all be under `OGC API - Processes` based Processing Service in future). `SAR_Toolbox`'s `items` block takes `recordId` not `uuid`, which we don't have for our 3m image. Let us look it up using `uuid` from above:

```bash
> python eodms_cli.py search --uuid2record -c RCMImageProducts --uuid 342ea023-5a9d-5157-b494-e24ec7a3b014

...
| EODMSRAPI | 2026-05-22 16:08:00 | RAPI Query URL: https://www.eodms-sgdot.nrcan-rncan.gc.ca/wes/rapi/search?collection=RCMImageProducts&query=%28CATALOG_IMAGE.START_DATETIME%3E%3D%272025-02-20T11%3A04%3A27Z%27+AND+CATALOG_IMAGE.START_DATETIME%3C%3D%272025-02-21T11%3A04%3A27Z%27%29+AND+ARCHIVE_IMAGE.ORDER_KEY%3D%27RCM2_OK3294733_PK3492600_1_3MCP36_20250220_110427_CH_CV_GRD%27&resultField=CATALOG_IMAGE.THE_GEOM_4326%2CSENSOR_BEAM.SPATIAL_RESOLUTION%2CARCHIVE_IMAGE.UNIQUE_IDENTIFIER&format=json&maxResults=5
| EODMSRAPI | 2026-05-22 16:08:04 | Number of RCMImageProducts images returned from RAPI: 1
3fa6cf78-0de9-572b-b735-52f5b9a4e284: order_key=RCM2_OK3294733_PK3492600_1_3MCP36_20250220_110427_CH_CV_GRD; record_id=31756869
```

Ok `record_id=32522100`. Plug this into the provided `./test/st_ard.json`, along with label for the `sequence_1`, `LabelName` fields. Submit the ARD request using this:

```bash
py eodms_cli.py process -pi SAR_Toolbox --inputs_json test\st_ard.json -u %EODMS_USER% -p %EODMS_PASSWORD% --submit

| EODMSRAPI | 2026-05-22 18:05:20 | Submitting order items...
| EODMSRAPI | 2026-05-22 18:05:20 | RAPI URL:

https://www.eodms-sgdot.nrcan-rncan.gc.ca/wes/rapi/order

| EODMSRAPI | 2026-05-22 18:05:20 | RAPI POST:

{"items": [{"collectionId": "RCMImageProducts", "recordId": "32522100", "parameters": {}}], "destinations": [], "vapRequest": {"sequence": {"sequence_1": "32522100_ard"}, "method": {"method-901-1": {"Category": "900", "Method": "901", "LabelName": "32522100_ard"}}, "deliveryLocation": "DOWNLOAD", "AllPol": "on", "pr_users_username": null}}

```

Wait...

```

[
  {
    "recordId": "32522100",
    "itemId": "10948941",
    "orderId": "3253864",
    "collectionId": "RCMImageProducts",
    "status": "AVAILABLE_FOR_STREAM",
    "dateRapiOrdered": "2026-05-22T18:05:20.531184-04:00"
  }
]
```

There we go. Submitted w/ orderId=3253864. We can check on it using...

```bash
> py eodms_cli.py download --list --order-id 3253864

...
  [4]  order_id : 3168001
        status   : AVAILABLE_FOR_STREAM
        items    : 1
        priority : Medium
        submitted: 2026-05-22T22:05:58Z
        name     : RAPI_Order_d1fa1655-4b76-4dd7-81b0-f44e070d62ef
        record_id: 32522100
        collection: RCMImageProducts
...
```

Not ready yet. Needs to say AVAILABLE_FOR_DOWNLOAD, not AVAILABLE_FOR_STREAM. Check again later...


```bash
> py eodms_cli.py download --list --order-id 3253864

...
  "order_id": "3168001",
  "status": "AVAILABLE_FOR_DOWNLOAD",
  "submitted": "2026-05-22T22:05:58Z",
...
  "destinations": [
    "https://data.eodms-sgdot.nrcan-rncan.gc.ca/rcm/carts/1bf52c4e-ecd7-4eb5-8948-2fd7b68f6d08/10948941/d1fa1655-4b76-4dd7-81b0-f44e070d62ef"
...
```

Says AVAILABLE_FOR_DOWNLOAD. Download the whole directory using

```bash
> py eodms_cli.py download --download-available      

Found 1 AVAILABLE_FOR_DOWNLOAD item(s).
Downloading 1 item(s) to .\downloads

| EODMSRAPI | 2026-05-22 20:58:50 | Downloading images...
| EODMSRAPI | 2026-05-22 20:59:00 | Getting list of current orders...
| EODMSRAPI | 2026-05-22 20:59:08 | Downloading image from Collection RCMImageProducts with Record Id 32522100 (RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH_HV_GRD\RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH.tif).
...
```

CEOS ARD downloaded locally, ready to use!

```bash
> ls .\downloads\RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH_HV_GRD               
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_bitmask.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_gammaToSigmaRatio.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HH_quickLook.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HV.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_HV_quickLook.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_localContributingArea.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_localIncAngle.tif
RCM1_OK3584454_PK3585363_1_5M19_20250429_110414_product.xml
RCM_EULA_GC_v3-1_20210202_UNCLASSIFIED.pdf
```

## Contact

If you have any questions or require support, please contact the EODMS Support Team at eodms-sgdot@nrcan-rncan.gc.ca.

## License

MIT License
