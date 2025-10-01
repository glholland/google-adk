"""Lightweight Congress API client helpers.

This module provides a thin wrapper around the U.S. Congress API that powers
https://api.congress.gov/.  The helpers here centralise authentication, handle
pagination, and expose ergonomic functions for collecting bill metadata that
downstream tools (for example, ADK pipelines) can build upon.

Environment variables (see the repository README for provisioning details):

	CONGRESS_API_BASE_URL   Base REST endpoint. Defaults to the public API.
	CONGRESS_API_KEY        API key provisioned by congress.gov.

Example:

	from congress import CongressAPIClient

	client = CongressAPIClient()
	bill = client.get_bill(118, "hr", 3746)
	print(bill["bill"])

The helpers intentionally return raw JSON dictionaries so that callers can
decide how to massage the data for their specific use-cases.
"""

from __future__ import annotations

import importlib
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, Optional

import requests
try:
	load_dotenv = importlib.import_module("dotenv").load_dotenv
except ModuleNotFoundError:  # pragma: no cover
	load_dotenv = None

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 30
MAX_API_PAGE_SIZE = 250


class CongressAPIError(RuntimeError):
	"""Raised when the Congress API returns an unexpected response."""


@dataclass(frozen=True)
class CongressAPIConfig:
	"""Configuration bundle for the Congress API client."""

	base_url: str
	api_key: str

	@classmethod
	def from_env(cls) -> "CongressAPIConfig":
		"""Build a configuration object from environment variables."""

		if load_dotenv:
			load_dotenv()

		base_url = os.getenv("CONGRESS_API_BASE_URL", "https://api.congress.gov/v3/bill")
		api_key = os.getenv("CONGRESS_API_KEY")

		missing = [name for name, value in (
			("CONGRESS_API_KEY", api_key),
		) if not value]

		if missing:
			readable_missing = ", ".join(missing)
			raise CongressAPIError(
				f"Missing required Congress API environment variables: {readable_missing}. "
				"Check your .env configuration."
			)

		return cls(
			base_url=base_url.rstrip("/"),
			api_key=api_key or ""
		)


class CongressAPIClient:
	"""HTTP client wrapper tailored for the Congress API."""

	def __init__(
		self,
		config: Optional[CongressAPIConfig] = None,
		*,
		session: Optional[requests.Session] = None,
		timeout: int = DEFAULT_TIMEOUT_SECONDS,
	) -> None:
		self.config = config or CongressAPIConfig.from_env()
		self.session = session or requests.Session()
		self.timeout = timeout

		# Congress API uses custom headers for authentication.
		self.session.headers.update({
			"Accept": "application/json",
			"X-Api-Key": self.config.api_key,
		})

	# ------------------------------------------------------------------
	# Private helpers
	# ------------------------------------------------------------------
	def _build_url(self, *segments: str) -> str:
		segments_clean = [segment.strip("/") for segment in segments if segment]
		return "/".join([self.config.base_url, *segments_clean])

	def _request(
		self,
		method: str,
		url: str,
		*,
		params: Optional[Dict[str, Any]] = None,
	) -> Dict[str, Any]:
		try:
			response = self.session.request(
				method,
				url,
				params=params,
				timeout=self.timeout,
			)
		except requests.RequestException as exc:  # pragma: no cover - network issues
			raise CongressAPIError(f"Network error contacting Congress API: {exc}") from exc

		if response.status_code >= 400:
			logger.error("Congress API error %s: %s", response.status_code, response.text[:500])
			raise CongressAPIError(
				f"Congress API returned status {response.status_code}: {response.text[:200]}"
			)

		try:
			return response.json()
		except ValueError as exc:
			logger.error("Congress API returned invalid JSON: %s", response.text[:200])
			raise CongressAPIError("Congress API returned invalid JSON payload") from exc

	def _paginate(
		self,
		path_segments: Iterable[str],
		*,
		params: Optional[Dict[str, Any]] = None,
		page_size: int = MAX_API_PAGE_SIZE,
		max_pages: Optional[int] = None,
	) -> Iterator[Dict[str, Any]]:
		"""Generic pagination helper yielding individual result items."""

		if page_size > MAX_API_PAGE_SIZE:
			raise ValueError(f"page_size cannot exceed {MAX_API_PAGE_SIZE}")

		params = dict(params or {})
		params.setdefault("format", "json")
		params.setdefault("offset", 0)
		params.setdefault("limit", page_size)

		pages_yielded = 0

		while True:
			url = self._build_url(*path_segments)
			payload = self._request("GET", url, params=params)

			results_container = payload.get("bills") if isinstance(payload, dict) else None
			if isinstance(results_container, dict):
				results_iterable = (
					results_container.get("bill")
					or results_container.get("items")
					or results_container.get("results")
					or []
				)
			elif isinstance(results_container, list):
				results_iterable = results_container
			else:
				results_iterable = []

			if isinstance(results_iterable, dict):
				results_iterable = [results_iterable]

			for result in results_iterable:
				yield result

			pagination = payload.get("pagination") if isinstance(payload, dict) else None
			if not isinstance(pagination, dict):
				pagination = {}

			total_pages = pagination.get("totalPages")
			next_page = pagination.get("next")

			pages_yielded += 1
			if max_pages is not None and pages_yielded >= max_pages:
				break

			if not next_page or (total_pages is not None and pages_yielded >= total_pages):
				break

			next_offset = pagination.get("nextOffset")
			if next_offset is None:
				next_offset = params["offset"] + params["limit"]
			params["offset"] = next_offset

	# ------------------------------------------------------------------
	# Public API surface
	# ------------------------------------------------------------------
	def list_bills(
		self,
		congress: int,
		*,
		bill_type: Optional[str] = None,
		introduced_since: Optional[str] = None,
		sponsor: Optional[str] = None,
		page_size: int = MAX_API_PAGE_SIZE,
		max_pages: Optional[int] = 1,
	) -> Dict[str, Any]:
		"""Return batched bill metadata.

		Args:
			congress: Numerical congress identifier (e.g. 118).
			bill_type: Optional filter ("hr", "s", "sres", ...).
			introduced_since: Optional ISO date string filter.
			sponsor: Optional bioguide ID filter.
			page_size: Number of results per page. Max 250 per API spec.
			max_pages: Number of pages to fetch. ``None`` fetches until exhaust.
		"""

		params: Dict[str, Any] = {"format": "json"}
		if introduced_since:
			params["introducedDateTime"] = introduced_since
		if sponsor:
			params["sponsorBioguideId"] = sponsor
		params["limit"] = min(page_size, MAX_API_PAGE_SIZE)

		path_segments = [str(congress)]
		if bill_type:
			path_segments.append(bill_type)

		payload: Dict[str, Any] = {"bills": []}
		bills: list[Dict[str, Any]] = []
		for bill in self._paginate(
			path_segments,
			params=params,
			page_size=params["limit"],
			max_pages=max_pages,
		):
			bills.append(bill)

		payload["bills"] = bills
		payload["metadata"] = {
			"congress": congress,
			"bill_type": bill_type,
			"fetched": len(bills),
			"max_pages": max_pages,
		}
		return payload

	def iter_bills(
		self,
		congress: int,
		*,
		bill_type: Optional[str] = None,
		introduced_since: Optional[str] = None,
		sponsor: Optional[str] = None,
		page_size: int = MAX_API_PAGE_SIZE,
		max_pages: Optional[int] = None,
	) -> Iterator[Dict[str, Any]]:
		"""Yield bill entries one by one, handling pagination transparently."""

		params: Dict[str, Any] = {"format": "json"}
		if introduced_since:
			params["introducedDateTime"] = introduced_since
		if sponsor:
			params["sponsorBioguideId"] = sponsor

		path_segments = [str(congress)]
		if bill_type:
			path_segments.append(bill_type)

		yield from self._paginate(
			path_segments,
			params=params,
			page_size=min(page_size, MAX_API_PAGE_SIZE),
			max_pages=max_pages,
		)

	def get_bill(
		self,
		congress: int,
		bill_type: str,
		bill_number: int,
		*,
		include_amendments: bool = False,
		include_actions: bool = False,
		include_summaries: bool = False,
	) -> Dict[str, Any]:
		"""Fetch detailed bill information.

		Args:
			congress: Numerical congress identifier (e.g. 118).
			bill_type: Bill type slug ("hr", "s", "hjres", ...).
			bill_number: Bill sequence number.
			include_amendments: Expand amendments collection.
			include_actions: Expand bill actions history.
			include_summaries: Expand summaries payload.
		"""

		path_segments = [str(congress), bill_type, str(bill_number)]

		params: Dict[str, Any] = {"format": "json"}
		if include_amendments:
			params.setdefault("amendments", "true")
		if include_actions:
			params.setdefault("actions", "true")
		if include_summaries:
			params.setdefault("summaries", "true")

		url = self._build_url(*path_segments)
		return self._request("GET", url, params=params)

	def get_bill_text(
		self,
		congress: int,
		bill_type: str,
		bill_number: int,
		text_version_code: Optional[str] = None,
	) -> Dict[str, Any]:
		"""Retrieve bill text metadata or a specific version payload.

		If ``text_version_code`` is ``None`` the Congress API returns the list of
		available text versions (including download URLs). When a code is supplied
		the API responds with the rendered text payload for that specific version.
		"""

		path_segments = [
			str(congress),
			bill_type,
			str(bill_number),
			"text",
		]
		if text_version_code:
			path_segments.append(text_version_code)
		url = self._build_url(*path_segments)
		params = {"format": "json"}
		return self._request("GET", url, params=params)


def get_client() -> CongressAPIClient:
	"""Convenience factory for a default-configured Congress API client."""

	return CongressAPIClient()


__all__ = [
	"CongressAPIClient",
	"CongressAPIConfig",
	"CongressAPIError",
	"get_client",
]


if __name__ == "__main__":  # pragma: no cover - manual smoke test helper
	logging.basicConfig(level=logging.INFO)
	client = get_client()
	sample = client.list_bills(118, bill_type="hr", max_pages=1, page_size=5)
	logger.info(
		"Fetched %s bills (Congress %s, type %s)",
		sample["metadata"]["fetched"],
		sample["metadata"]["congress"],
		sample["metadata"]["bill_type"],
	)
