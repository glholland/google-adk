"""Produce a JSON snapshot of bills introduced in the past week.

This script consumes the Congress API via the helper client declared in
``congress.py``. It aggregates bill listings, detailed metadata, and the
latest public text versions (including inline HTML where available) into a JSON
artifact that downstream tooling—such as Google ADK transforms—can ingest.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence

import xml.etree.ElementTree as ET

import congress

try:  # pragma: no cover - optional dependency
	from tqdm.auto import tqdm  # type: ignore[import]
except Exception:  # pragma: no cover - graceful fallback
	tqdm = None

from html.parser import HTMLParser

_progress_notice_emitted = set()

CongressAPIErrorType = getattr(congress, "CongressAPIError", RuntimeError)

logger = logging.getLogger(__name__)


def _parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
	"""Parse command-line arguments."""

	parser = argparse.ArgumentParser(
		description="Collect bills introduced within a recent time window and write "
		"their metadata and text to JSON.",
	)
	parser.add_argument(
		"--days",
		type=int,
		default=7,
		help="Number of days back from now to include (default: 7).",
	)
	parser.add_argument(
		"--output",
		type=Path,
		default=Path("data/bills_this_week.json"),
		help="Destination JSON file (default: data/bills_this_week.json).",
	)
	parser.add_argument(
		"--congress",
		type=int,
		default=None,
		help="Override the congress number (auto-detected by default).",
	)
	parser.add_argument(
		"--page-size",
		type=int,
		default=100,
		help="Page size for Congress API pagination (default: 100).",
	)
	parser.add_argument(
		"--log-level",
		default="INFO",
		help="Python logging level (default: INFO).",
	)
	parser.add_argument(
		"--no-progress",
		action="store_true",
		help="Disable the live progress bar while fetching bills.",
	)
	parser.add_argument(
		"--max-pages",
		type=int,
		default=None,
		help="Limit the number of paging requests against the Congress API.",
	)
	parser.add_argument(
		"--max-bills",
		type=int,
		default=None,
		help="Stop after collecting this many bills (useful for quick smoke tests).",
	)
	parser.add_argument(
		"--text-output",
		type=Path,
		default=None,
		help=(
			"When provided, download full text for each bill, write it to the given JSON file, "
			"and embed the bundle inside the primary snapshot."
		),
	)
	parser.add_argument(
		"--text-dir",
		type=Path,
		default=None,
		help="Directory where per-bill full-text JSON files should be written.",
	)
	parser.add_argument(
		"--text-format",
		choices=sorted(_TEXT_FORMAT_PRIORITIES.keys()),
		default="formatted_text",
		help="Preferred text format to download when fetching bill content.",
	)
	parser.add_argument(
		"--markdown-dir",
		type=Path,
		default=None,
		help="Directory where cleaned bill text should be written as Markdown files.",
	)
	return parser.parse_args(list(argv) if argv is not None else None)


def _infer_congress_number(reference_date: dt.date) -> int:
	"""Approximate the sitting Congress for the given date."""

	year = reference_date.year
	congress_number = ((year - 1789) // 2) + 1

	# Congresses begin on 3 January of odd-numbered years. If we're in an even
	# year before 3 January, the prior congress is still in session.
	if reference_date.year % 2 == 0 and reference_date < dt.date(reference_date.year, 1, 3):
		congress_number -= 1

	return max(congress_number, 1)


def _normalise_bill_type(bill: Dict[str, Any]) -> Optional[str]:
	for key in ("type", "billType", "bill_type", "billCode"):
		value = bill.get(key)
		if value:
			return str(value).lower()
	return None


def _extract_bill_number(bill: Dict[str, Any]) -> Optional[int]:
	for key in ("number", "billNumber", "bill_number"):
		value = bill.get(key)
		if value is None:
			continue
		try:
			return int(value)
		except (TypeError, ValueError):
			try:
				return int(str(value).lstrip("0"))
			except ValueError:
				return None
	return None

_TEXT_FORMAT_PRIORITIES: Dict[str, Sequence[str]] = {
	"formatted_xml": ("Formatted XML", "XML", "Formatted Text", "Text", "HTML"),
	"formatted_text": ("Formatted Text", "HTML", "Text", "Formatted XML", "XML"),
	"pdf": ("PDF",),
}

_BLOCK_TAGS = {
	"article",
	"aside",
	"blockquote",
	"body",
	"br",
	"div",
	"dl",
	"fieldset",
	"figcaption",
	"figure",
	"footer",
	"form",
	"h1",
	"h2",
	"h3",
	"h4",
	"h5",
	"h6",
	"header",
	"hr",
	"li",
	"main",
	"nav",
	"ol",
	"p",
	"pre",
	"section",
	"table",
	"tbody",
	"td",
	"tfoot",
	"th",
	"thead",
	"tr",
	"ul",
}


class _PlainTextExtractor(HTMLParser):
	def __init__(self) -> None:
		super().__init__(convert_charrefs=True)
		self._chunks: list[str] = []

	def handle_starttag(self, tag: str, attrs):  # type: ignore[override]
		tag_lower = tag.lower()
		if tag_lower == "br":
			self._chunks.append("\n")
		elif tag_lower in _BLOCK_TAGS:
			self._append_block_break()

	def handle_endtag(self, tag: str):  # type: ignore[override]
		if tag.lower() in _BLOCK_TAGS:
			self._append_block_break()

	def handle_data(self, data: str):  # type: ignore[override]
		if not data:
			return
		self._chunks.append(data)

	def _append_block_break(self) -> None:
		if self._chunks and not self._chunks[-1].endswith("\n"):
			self._chunks.append("\n")

	def get_text(self) -> str:
		joined = "".join(self._chunks)
		joined = re.sub(r"\r\n?", "\n", joined)
		joined = re.sub(r"\n{3,}", "\n\n", joined)
		joined = re.sub(r"[ \t]{2,}", " ", joined)
		lines = [line.strip() for line in joined.splitlines()]
		collapsed: list[str] = []
		for line in lines:
			if not line:
				if collapsed and collapsed[-1] != "":
					collapsed.append("")
				continue
			collapsed.append(line)
		while collapsed and collapsed[-1] == "":
			collapsed.pop()
		return "\n".join(collapsed).strip()


def _extract_xml_text(content: str) -> Optional[str]:
	try:
		stripped = re.sub(r"<!DOCTYPE[^>]*>", "", content, flags=re.IGNORECASE | re.DOTALL)
		root = ET.fromstring(stripped)
		text = "".join(root.itertext())
		text = re.sub(r"\r\n?", "\n", text)
		text = re.sub(r"\n{3,}", "\n\n", text)
		text = re.sub(r"[ \t]{2,}", " ", text)
		lines = [line.strip() for line in text.splitlines()]
		clean = "\n".join(line for line in lines if line).strip()
		return clean or None
	except Exception:
		return None


def _extract_html_text(content: str) -> str:
	parser = _PlainTextExtractor()
	try:
		parser.feed(content)
		parser.close()
	except Exception:
		return content
	return parser.get_text()


def _strip_markup(content: str, content_type: Optional[str]) -> str:
	if content_type and "xml" in content_type.lower():
		txt = _extract_xml_text(content)
		if txt:
			return txt
	return _extract_html_text(content)


def _choose_format(formats: Sequence[Dict[str, Any]], preferred_key: str) -> Optional[Dict[str, Any]]:
	"""Select the best matching format entry based on preference ordering."""

	priorities = _TEXT_FORMAT_PRIORITIES.get(preferred_key, _TEXT_FORMAT_PRIORITIES["formatted_text"])
	fallback: Optional[Dict[str, Any]] = None

	for preferred in priorities:
		for fmt in formats:
			fmt_type = str(fmt.get("type", ""))
			if fmt_type.lower() == preferred.lower():
				return fmt
			if fallback is None:
				fallback = fmt

	return fallback


def _download_format(client: Any, fmt: Dict[str, Any]) -> Dict[str, Any]:
	url = fmt.get("url")
	fmt_type = fmt.get("type")

	payload: Dict[str, Any] = {
		"url": url,
		"type": fmt_type,
		"content_type": None,
		"content": None,
		"error": None,
	}

	if not url:
		payload["error"] = "missing url"
		return payload

	try:
		response = client.session.get(
			url,
			timeout=getattr(client, "timeout", 30),
			headers={"Accept": "*/*"},
		)
		response.raise_for_status()
	except Exception as exc:  # pragma: no cover - network variability
		payload["error"] = str(exc)
		return payload

	content_type = response.headers.get("Content-Type")
	payload["content_type"] = content_type

	if (fmt.get("type") or "").lower() == "pdf" or (content_type and "pdf" in content_type.lower()):
		payload["error"] = "binary content (PDF) not embedded"
		return payload

	# Only attempt to decode text payloads; binary assets should be downloaded separately.
	if response.apparent_encoding:
		response.encoding = response.apparent_encoding

	try:
		payload["content"] = response.text
	except Exception as exc:  # pragma: no cover - encoding edge case
		payload["error"] = f"failed to decode content: {exc}"

	return payload


def _collect_text_versions(
	client: Any,
	congress_number: int,
	bill_type: str,
	bill_number: int,
	preferred_format: str,
) -> Dict[str, Any]:
	"""Retrieve bill text metadata and inline formatted content when available."""

	try:
		listing_payload = client.get_bill_text(congress_number, bill_type, bill_number, None)
	except CongressAPIErrorType as exc:
		logger.warning(
			"Failed to list text versions for %s%s: %s",
			bill_type,
			bill_number,
			exc,
		)
		return {"error": str(exc)}

	versions: list[Dict[str, Any]] = []

	if isinstance(listing_payload, dict):
		raw_versions = listing_payload.get("textVersions") or listing_payload.get("text_versions")
		if isinstance(raw_versions, dict):
			raw_versions = (
				raw_versions.get("items")
				or raw_versions.get("versions")
				or raw_versions.get("version")
				or []
			)

		if isinstance(raw_versions, list):
			for entry in raw_versions:
				if not isinstance(entry, dict):
					continue

				label = entry.get("type") or entry.get("name") or entry.get("code")
				available_formats: list[Dict[str, Any]] = []

				formats = entry.get("formats")
				if isinstance(formats, list):
					for fmt in formats:
						if not isinstance(fmt, dict):
							continue
						fmt_type = fmt.get("type")
						fmt_url = fmt.get("url")
						if fmt_type and fmt_url:
							available_formats.append({"type": fmt_type, "url": fmt_url})
				chosen_format = _choose_format(available_formats, preferred_format)
				downloaded: Optional[Dict[str, Any]] = None

				if chosen_format is not None:
					downloaded = _download_format(client, chosen_format)
				else:
					downloaded = {
						"url": None,
						"type": None,
						"content_type": None,
						"content": None,
						"error": "no formats available",
					}

				versions.append(
					{
						"label": label,
						"date": entry.get("date"),
						"formats": available_formats,
						"downloaded_format": downloaded,
					}
				)

	return {
		"versions": versions,
		"raw": listing_payload,
	}


def _render_version_markdown(version: Dict[str, Any]) -> Optional[str]:
	downloaded = version.get("downloaded_format")
	if not isinstance(downloaded, dict):
		return None
	if downloaded.get("error"):
		return None
	content = downloaded.get("content")
	if not isinstance(content, str) or not content.strip():
		return None
	clean = _strip_markup(content, downloaded.get("content_type"))
	if not clean:
		return None
	label = version.get("label") or "Text"
	parts = [f"## {label}", "", clean.strip()]
	return "\n".join(parts).strip()


def _build_markdown_document(bill: Dict[str, Any], text_payload: Dict[str, Any]) -> Optional[str]:
	versions = text_payload.get("versions")
	if not isinstance(versions, list):
		return None
	sections: list[str] = []
	for version in versions:
		if not isinstance(version, dict):
			continue
		section = _render_version_markdown(version)
		if section:
			sections.append(section)
	if not sections:
		return None

	headline = f"# {bill['bill_id'].upper()} (Congress {bill['congress']})"
	meta_lines = [
		f"- **Bill type:** `{bill['bill_type']}`",
		f"- **Bill number:** `{bill['bill_number']}`",
	]
	listing = bill.get("listing")
	if isinstance(listing, dict):
		introduced = listing.get("introducedDateTime") or listing.get("introducedDate")
		if introduced:
			meta_lines.append(f"- **Introduced:** {introduced}")
	meta_block = "\n".join(meta_lines)
	body = "\n\n".join(sections)
	return f"{headline}\n\n{meta_block}\n\n{body}\n"


def _progress_bar(enabled: bool, description: str):
	"""Return a tqdm progress bar or ``None`` if disabled."""

	if not enabled:
		return None

	if tqdm is None:
		if "missing" not in _progress_notice_emitted:
			logger.info(
				"Progress bar disabled because tqdm is not installed. Run 'pip install -r requirements.txt' to enable it."
			)
			_progress_notice_emitted.add("missing")
		return None

	if not sys.stderr.isatty():  # avoid clutter when not attached to a TTY
		if "tty" not in _progress_notice_emitted:
			logger.debug("Progress bar suppressed because stderr is not a TTY.")
			_progress_notice_emitted.add("tty")
		return None

	kwargs = {
		"desc": description,
		"unit": "bill",
		"leave": True,
		"dynamic_ncols": True,
	}
	try:
		return tqdm(colour="cyan", **kwargs)  # type: ignore[arg-type]
	except TypeError:  # pragma: no cover - older tqdm versions
		return tqdm(**kwargs)


def collect_recent_bills(
	client: Any,
	congress_number: int,
	introduced_since: str,
	*,
	page_size: int,
	show_progress: bool,
	max_pages: Optional[int],
	max_bills: Optional[int],
	include_text: bool,
	preferred_text_format: str,
) -> Dict[str, Any]:
	"""Collect bill metadata and associated text for the specified window.

	Args:
		client: Configured Congress API client.
		congress_number: Congress identifier (e.g. 119).
		introduced_since: ISO8601 timestamp lower bound.
		page_size: API pagination size.
		show_progress: Whether to display the tqdm progress bar.
		max_pages: Optional pagination cap.
		max_bills: Optional limit on the number of bills to collect.
		include_text: Whether to fetch full text payloads.
		preferred_text_format: Which downloadable format to prioritise when
			collecting text (keys from ``_TEXT_FORMAT_PRIORITIES``).
	"""

	logger.info(
		"Collecting bills for Congress %s introduced since %s",
		congress_number,
		introduced_since,
	)

	bills: list[Dict[str, Any]] = []
	seen_ids: set[str] = set()

	iterator = client.iter_bills(
		congress_number,
		introduced_since=introduced_since,
		page_size=page_size,
		max_pages=max_pages,
	)

	progress = _progress_bar(show_progress, "Fetching bills")

	try:
		for listing in iterator:
			bill_type = _normalise_bill_type(listing)
			bill_number = _extract_bill_number(listing)

			if not bill_type or bill_number is None:
				logger.debug("Skipping bill due to missing type/number: %s", listing)
				continue

			bill_id = f"{bill_type}{bill_number}"
			if bill_id in seen_ids:
				continue
			seen_ids.add(bill_id)

			if progress is not None:
				progress.set_postfix_str(bill_id)
			elif len(bills) % 25 == 0 and bills:
				logger.info("Processed %s bills so far (latest: %s)", len(bills), bill_id)

			try:
				detail = client.get_bill(
					congress_number,
					bill_type,
					bill_number,
					include_actions=True,
					include_summaries=True,
				)
			except CongressAPIErrorType as exc:
				logger.warning("Failed to fetch bill detail for %s: %s", bill_id, exc)
				detail = {"error": str(exc)}

			text_data = (
				_collect_text_versions(
					client,
					congress_number,
					bill_type,
					bill_number,
					preferred_text_format,
				)
				if include_text
				else None
			)

			bill_record = {
				"congress": congress_number,
				"bill_id": bill_id,
				"bill_type": bill_type,
				"bill_number": bill_number,
				"listing": listing,
				"detail": detail,
				"text": text_data,
			}
			bills.append(bill_record)

			if progress is not None:
				progress.update(1)

			if max_bills is not None and len(bills) >= max_bills:
				logger.info("Reached --max-bills limit (%s); stopping early.", max_bills)
				break
	finally:
		if progress is not None:
			progress.close()

	logger.info("Collected %s bills introduced in the period", len(bills))
	return {
		"metadata": {
			"congress": congress_number,
			"introduced_since": introduced_since,
			"collected_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
			"count": len(bills),
		},
		"bills": bills,
	}


def main(argv: Optional[Iterable[str]] = None) -> None:
	"""Entry point for command-line execution."""

	args = _parse_args(argv)
	logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO))

	now_utc = dt.datetime.now(dt.timezone.utc)
	introduced_since = (now_utc - dt.timedelta(days=args.days)).isoformat(timespec="seconds")

	congress_number = args.congress or _infer_congress_number(now_utc.date())

	client_factory = getattr(congress, "get_client", None)
	if client_factory is None:
		raise RuntimeError("The congress module must expose get_client().")
	client = client_factory()

	snapshot = collect_recent_bills(
		client,
		congress_number,
		introduced_since,
		page_size=args.page_size,
		show_progress=not args.no_progress,
		max_pages=args.max_pages,
		max_bills=args.max_bills,
		include_text=(
			args.text_output is not None
			or args.text_dir is not None
			or args.markdown_dir is not None
		),
		preferred_text_format=args.text_format,
	)

	output_path: Path = args.output
	output_path.parent.mkdir(parents=True, exist_ok=True)

	text_snapshot: Optional[Dict[str, Any]] = None
	texts_for_aggregate: list[Dict[str, Any]] = []
	per_bill_dir: Optional[Path] = args.text_dir
	if per_bill_dir is not None:
		per_bill_dir.mkdir(parents=True, exist_ok=True)
	markdown_dir: Optional[Path] = args.markdown_dir
	if markdown_dir is not None:
		markdown_dir.mkdir(parents=True, exist_ok=True)

	if args.text_output is not None or per_bill_dir is not None or markdown_dir is not None:
		down_ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
		for bill in snapshot["bills"]:
			text_payload = bill.get("text")
			if not text_payload:
				continue

			text_copy = copy.deepcopy(text_payload)
			texts_for_aggregate.append(
				{
					"bill_id": bill["bill_id"],
					"bill_type": bill["bill_type"],
					"bill_number": bill["bill_number"],
					"congress": bill["congress"],
					"downloaded_at": down_ts,
					"text": text_copy,
				}
			)

			exports: list[str] = []
			markdown_exports: list[str] = []
			per_bill_path: Optional[Path] = None
			if per_bill_dir is not None:
				per_bill_path = per_bill_dir / f"{bill['bill_id']}.json"
				per_bill_payload = {
					"metadata": {
						"bill_id": bill["bill_id"],
						"bill_type": bill["bill_type"],
						"bill_number": bill["bill_number"],
						"congress": bill["congress"],
						"downloaded_at": down_ts,
					},
					"text": text_copy,
				}
				per_bill_path.write_text(json.dumps(per_bill_payload, indent=2), encoding="utf-8")
				exports.append(str(per_bill_path))

			if args.text_output is not None:
				exports.append(str(args.text_output))

			if markdown_dir is not None:
				markdown_doc = _build_markdown_document(bill, text_copy)
				if markdown_doc:
					md_path = markdown_dir / f"{bill['bill_id']}.md"
					md_path.write_text(markdown_doc, encoding="utf-8")
					markdown_exports.append(str(md_path))

			if exports:
				bill["text_exports"] = exports
			if markdown_exports:
				bill["markdown_exports"] = markdown_exports
			bill.pop("text", None)

	if args.text_output is not None or texts_for_aggregate:
		text_snapshot = {
			"metadata": snapshot["metadata"],
			"texts": texts_for_aggregate,
		}
		snapshot["embedded_text"] = text_snapshot

	output_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

	logger.info("Written bill snapshot to %s", output_path)

	if text_snapshot is not None and args.text_output is not None:
		text_output_path: Path = args.text_output
		text_output_path.parent.mkdir(parents=True, exist_ok=True)
		text_output_path.write_text(json.dumps(text_snapshot, indent=2), encoding="utf-8")
		logger.info("Written bill text snapshot to %s", text_output_path)


if __name__ == "__main__":
	main()
