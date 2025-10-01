# Congressional bills but readable

This is a work in progress.

This dir is to contain a python script that can collect congressional bills, use the Google ADK to parse it, and then output a more human-readable version of the bill.

## google-adk

Check the [docs](https://google.github.io/adk-docs/) for more information on how to use the ADK.

## congress api

The docs for the congress api can be found [here](https://gpo.congress.gov/).

## Environment setup

The tool directory ships with a standalone virtual environment (`bin/`,
`lib/`, etc.), but you can also create your own fresh environment:

1. Create and activate a virtual environment (optional but recommended):

    ```bash
    python3 -m venv .venv
    source .venv/bin/activate
    ```

2. Install the required dependencies (includes the optional `tqdm`
    progress bar utility):

    ```bash
    pip install -r requirements.txt
    ```

## Usage

1. Duplicate `congress/.env.example` (or create a new `.env`) and populate the
   required credentials:

    ```dotenv
    CONGRESS_API_BASE_URL=https://api.congress.gov/v3/bill
    CONGRESS_API_KEY=your-api-key
    ```

2. (Optional) If you did not install via the section above, ensure the
    dependencies are available (`pip install -r requirements.txt`).

3. Use the lightweight client to collect bill metadata:

    ```python
    from congress import CongressAPIClient

    client = CongressAPIClient()

    # Batch-fetch the latest 10 House bills from the 118th Congress
    response = client.list_bills(118, bill_type="hr", page_size=10, max_pages=1)
    print(response["metadata"])

    # Stream individual bill records
    for bill in client.iter_bills(118, bill_type="hr", max_pages=1):
        print(bill["number"], bill["title"], bill.get("introducedDate"))

    # Retrieve detailed information (including actions) for a specific bill
    details = client.get_bill(118, "hr", 3746, include_actions=True)
    print(details["bill"]["title"])

    # Fetch the enrolled bill text
    text_payload = client.get_bill_text(118, "hr", 3746, text_version_code="enr")
    print(text_payload["text"]["versions"][0]["content"][:500])
    ```

All helper methods return the raw JSON payloads from the Congress API so that
downstream processing (including Google ADK pipelines) can reshape the data as
needed.

## Weekly snapshot utility

To capture a JSON snapshot of every bill introduced within the last seven days,
run:

```bash
python3 this_week.py --output data/bills_this_week.json
```

Flags of note:

- `--days`: Change the look-back window (default: 7 days).
- `--congress`: Override the automatically detected congress number.
- `--page-size`: Tune pagination size for the underlying API calls.
- `--no-progress`: Disable the live progress bar (enabled when `tqdm` is
    installed and the script is run in a TTY).
- `--max-pages`: Cap the number of Congress API pages requested during the
    listing phase.
- `--max-bills`: Collect only the first N bills—helpful for smoketests.
- `--text-output`: When provided, download the full text for each bill and
    write it to the specified JSON file. The primary snapshot also embeds the
    full-text bundle under `embedded_text` so downstream consumers can access the
    content from a single artifact.
- `--text-dir`: Emit one JSON file per bill containing the captured text
    payload. Files are named after each bill identifier (for example,
    `hr123.json`) and retain any embedded links present in the source HTML/XML.
- `--text-format`: Choose which downloadable format to fetch (`formatted_text`,
    `formatted_xml`, or `pdf`). Text-based formats are embedded directly in the
    JSON payload; PDF downloads are referenced but not inlined.
- `--markdown-dir`: Produce one Markdown file per bill containing the cleaned,
    tag-free text, ready for downstream ingestion (for example, via Google
    ADK/Gemini pipelines).

The resulting JSON file includes both the raw metadata returned by the Congress
API and, when enabled, an `embedded_text` section containing the latest
available text for each bill. This makes the snapshot a convenient single-source
artifact for downstream ADK parsing while still supporting optional standalone
exports.

### Example commands

Collect the default seven-day snapshot and write only the metadata file:

```bash
python this_week.py --output data/bills_this_week.json
```

Download the latest three days of bills, save detailed text exports, and create
clean Markdown ready for Gemini ingestion:

```bash
python this_week.py \
    --days 3 \
    --max-bills 25 \
    --output data/bills_recent.json \
    --text-output data/bill_text.json \
    --text-dir data/fulltext \
    --text-format formatted_xml \
    --markdown-dir data/markdown
```
