#!/usr/bin/env python
"""Validate packages' meta.yaml and generate an output directory with json/images to be uploaded on Github Pages"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from dataclasses import KW_ONLY, dataclass, field
from importlib.resources import files
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, Literal, cast, override

import httpx2
import jsonschema
import yaml
from github import Auth, Github
from httpx_limiter import Rate
from httpx_limiter.aiolimiter import AiolimiterAsyncLimiter
from httpx_limiter.httpx2 import AbstractRateLimiterRepository, AsyncMultiRateLimitedTransport
from httpx_retries import Retry, RetryTransport
from PIL import Image

from ._logging import log, setup_logging

if TYPE_CHECKING:
    from collections.abc import Awaitable, Generator, Iterable, Mapping, Sequence
    from importlib.resources.abc import Traversable

    from .schema import ScverseEcosystemPackages  # pyright: ignore[reportMissingModuleSource]


# Constants
HERE = Path(__file__).parent
IMAGE_SIZE = 512
CORE_ORDER_CATEGORIES = frozenset({"core-datastructure", "core-framework"})


class ValidationError(Exception):
    pass


RE_RTD = re.compile(
    r"https?://(?P<domain>.*\.(?:readthedocs\.io|rtfd\.io|readthedocs-hosted\.com))/(?P<version>en/[^/]+)(?P<path>.*)"
)


@dataclass
class HTTPValidator[E = str]:
    """Validate HTTP URLs."""

    client: httpx2.AsyncClient
    _: KW_ONLY
    validated: set[E] = field(default_factory=set)


@dataclass
class LinkChecker(HTTPValidator):
    """Track known links and validate URLs."""

    name: str

    async def __call__(self, url: str, context: str) -> None:
        """Check if URL is duplicate, validate it exists, and register it.

        Parameters
        ----------
        url
            The URL to check and register
        context
            Context information for error messages (e.g., file being validated)
        """
        if m := re.fullmatch(RE_RTD, url):
            new_url = f"https://{m['domain']}/" + (f"page{m['path']}" if m["path"].strip("/") else "")
            msg = (
                f"{self.name}:{context}: "
                f"Please use the default version in ReadTheDocs URLs instead of {m['version']!r}:\n"
                f"{url}\n->\n{new_url}"
            )
            raise ValidationError(msg)
        if url in self.validated:
            msg = f"{self.name}:{context}: Duplicate link: {url}"
            raise ValidationError(msg)

        try:
            response = await self.client.head(url)
        except Exception as e:
            msg = f"{self.name}:{context}: URL {url} is not reachable: {e}"
            raise ValidationError(msg) from e

        if response.status_code != httpx2.codes.OK:
            msg = f"{self.name}:{context}: URL {url} is not reachable (error {response.status_code}). "
            raise ValidationError(msg)

        self.validated.add(url)
        log.info(f"Validated {self.name} URL for {context}: {url!r}")


RE_RTD_DOMAIN = re.compile(r"https?://(?P<domain>[^/]+\.(?:readthedocs\.io|rtfd\.io|readthedocs-hosted\.com))(?:/|$)")


def inventory_candidates(meta: ScverseEcosystemPackages) -> list[str]:
    """Where to look for a package's `objects.inv`, most likely location first.

    Empty for a package that has none to look for: one in another language, or one whose `inventory`
    is explicitly null.
    A set `inventory` is taken as given, an absent one is guessed from `documentation_home`:

    - On a recognizable ReadTheDocs domain, `/page/` redirects to the default version's inventory,
      so the docs link's own path is irrelevant.
    - Otherwise the docs link is assumed to be the documentation root, falling back to `/page/` on
      the bare domain: ReadTheDocs serves a custom domain from its root, redirect included, so that
      is the only place such a redirect can be.
    """
    if meta.get("language") != "Python":
        return []
    if inventory := meta.get("inventory"):
        return [f"{inventory}objects.inv"]
    if "inventory" in meta:  # explicitly null: the package publishes none
        return []
    if m := RE_RTD_DOMAIN.match(docs_home := meta["documentation_home"]):
        return [f"https://{m['domain']}/page/objects.inv"]
    # A fragment or query is never part of a path, and appending to one would request the bare page.
    root = re.split(r"[#?]", docs_home)[0].rstrip("/")
    origin = "/".join(root.split("/", 3)[:3])
    return [f"{root}/objects.inv", f"{origin}/page/objects.inv"]


@dataclass
class InventoryChecker(HTTPValidator):
    """Resolve where each package serves its intersphinx inventory, and check that it is there."""

    roots: dict[str, str] = field(default_factory=dict)

    async def __call__(self, candidates: Sequence[str], context: str) -> None:
        """Record the root under which the first reachable candidate `objects.inv` is served."""
        for url in candidates:
            try:
                response = await self.client.head(url)
            except Exception as e:
                log.debug(f"inventory:{context}: {url} is not reachable: {e}")
                continue
            if response.status_code == httpx2.codes.OK:
                # `/page/` redirects to whichever version the project currently serves, so follow it.
                # Any other URL is kept as written, or a redirect stub could downgrade it to http://.
                resolved = str(response.url) if url.endswith("/page/objects.inv") else url
                self.roots[context] = resolved.removesuffix("objects.inv")
                log.info(f"Validated inventory URL for {context}: {self.roots[context]!r}")
                return
        msg = (
            f"inventory:{context}: No inventory found at {', '.join(candidates)}. "
            "Set `inventory` to the URL your `objects.inv` is served under, or to `null` if there is none."
        )
        raise ValidationError(msg)


@dataclass
class GitHubUserValidator(HTTPValidator):
    """Validate GitHub usernames using the GitHub API."""

    github_token: str | None = None

    async def __call__(self, usernames: Sequence[str], context: str) -> None:
        """Validate that a GitHub username exists.

        Parameters
        ----------
        username
            The GitHub username to validate
        context
            Context information for error messages (e.g., file being validated)
        """

        if not (unvalidated := list(set(usernames) - self.validated)):
            return

        headers = {}
        if self.github_token:
            headers["Authorization"] = f"token {self.github_token}"

        q = "\n".join(f"user{i}: user(login: {json.dumps(name)}) {{ login }}" for i, name in enumerate(unvalidated))

        try:
            response = await self.client.post(
                "https://api.github.com/graphql", headers=headers, json={"query": f"query {{ {q} }}"}
            )
        except Exception as e:
            msg = f"{context}: Failed to validate GitHub users {unvalidated!r}: {e}"
            raise ValidationError(msg) from e

        if response.status_code != httpx2.codes.OK:
            msg = f"{context}: Failed to validate GitHub users {unvalidated!r} (error {response.status_code})"
            raise ValidationError(msg)

        gql_response = response.json()
        if errors := gql_response.get("errors"):
            error_msgs = "\n".join(f"- {error['message']}" for error in errors)
            msg = f"{context}: Failed to validate GitHub users {unvalidated!r}:\n{error_msgs}"
            raise ValidationError(msg)

        self.validated |= set(unvalidated)
        log.info(f"Validated GitHub users for {context}: {unvalidated!r}")


@dataclass
class PyPIValidator(HTTPValidator):
    """Validate PyPI package names against the PyPI API and record the released version."""

    versions: dict[str, str] = field(default_factory=dict)

    async def __call__(self, package_name: str, context: str) -> None:
        """Validate that a PyPI package exists and remember its latest version.

        Parameters
        ----------
        package_name
            The PyPI package name to validate
        context
            Context information for error messages (e.g., file being validated)
        """
        if package_name in self.versions:
            return

        try:
            response = await self.client.get(f"https://pypi.org/pypi/{package_name}/json")
        except Exception as e:
            msg = f"{context}: Failed to validate PyPI package {package_name!r}: {e}"
            raise ValidationError(msg) from e

        if response.status_code == httpx2.codes.NOT_FOUND:
            msg = f"{context}: PyPI package {package_name!r} does not exist"
            raise ValidationError(msg)
        if response.status_code != httpx2.codes.OK:
            msg = f"{context}: Failed to validate PyPI package {package_name!r} (error {response.status_code})"
            raise ValidationError(msg)

        self.versions[package_name] = str(response.json()["info"]["version"])
        log.info(f"Validated PyPI package for {context}: {package_name} {self.versions[package_name]}")


@dataclass
class CondaValidator(HTTPValidator):
    """Validate Conda package identifiers using the Anaconda API and record the released version."""

    versions: dict[str, str] = field(default_factory=dict)

    async def __call__(self, package_spec: str, context: str) -> None:
        """Validate that a Conda package exists.

        Parameters
        ----------
        package_spec
            The Conda package specification (e.g., "conda-forge::scanpy")
        context
            Context information for error messages (e.g., file being validated)
        """
        if package_spec in self.versions:
            return

        # Parse channel and package name
        if "::" not in package_spec:
            msg = f"{context}: Invalid Conda package spec {package_spec!r} (expected format: channel::package)"
            raise ValidationError(msg)

        channel, package_name = package_spec.split("::", 1)

        # Check package exists on the channel
        try:
            response = await self.client.get(f"https://api.anaconda.org/package/{channel}/{package_name}")
        except Exception as e:
            msg = f"{context}: Failed to validate Conda package '{package_spec}': {e}"
            raise ValidationError(msg) from e

        if response.status_code == httpx2.codes.NOT_FOUND:
            msg = f"{context}: Conda package '{package_spec}' does not exist"
            raise ValidationError(msg)
        if response.status_code != httpx2.codes.OK:
            msg = f"{context}: Failed to validate Conda package '{package_spec}' (error {response.status_code})"
            raise ValidationError(msg)

        self.versions[package_spec] = str(response.json()["latest_version"])
        log.info(f"Validated Conda package for {context}: {package_spec} {self.versions[package_spec]}")


@dataclass
class CRANValidator(HTTPValidator):
    """Validate CRAN package names using the CRAN API and record the released version."""

    versions: dict[str, str] = field(default_factory=dict)

    async def __call__(self, package_name: str, context: str) -> None:
        """Validate that a CRAN package exists.

        Parameters
        ----------
        package_name
            The CRAN package name to validate
        context
            Context information for error messages (e.g., file being validated)
        """
        if package_name in self.versions:
            return

        # CRAN packages can be checked via the packages database
        try:
            response = await self.client.get(f"https://crandb.r-pkg.org/{package_name}")
        except Exception as e:
            msg = f"{context}: Failed to validate CRAN package '{package_name}': {e}"
            raise ValidationError(msg) from e

        if response.status_code == httpx2.codes.NOT_FOUND:
            msg = f"{context}: CRAN package '{package_name}' does not exist"
            raise ValidationError(msg)
        if response.status_code != httpx2.codes.OK:
            msg = f"{context}: Failed to validate CRAN package '{package_name}' (error {response.status_code})"
            raise ValidationError(msg)

        self.versions[package_name] = str(response.json()["Version"])
        log.info(f"Validated CRAN package for {context}: {package_name} {self.versions[package_name]}")


BIOC_VIEWS_URLS: Mapping[Literal["release", "devel"], str] = {
    channel: f"https://bioconductor.org/packages/{channel}/bioc/VIEWS" for channel in ("release", "devel")
}
RE_BIOC_VERSION = re.compile(r"^Package: (\S+)\nVersion: (\S+)$", re.MULTILINE)


@dataclass
class BioconductorValidator(HTTPValidator):
    """Validate Bioconductor package names and record the released version."""

    versions: dict[str, str] = field(default_factory=dict)

    async def __call__(self, package_name: str, context: str) -> None:
        """Validate that a Bioconductor package exists and remember its latest version.

        Parameters
        ----------
        package_name
            The Bioconductor package name to validate
        context
            Context information for error messages (e.g., file being validated)
        """
        if not self.versions:
            vs_r, vs_d = await asyncio.gather(
                self.load_versions(context, channel="release"),
                self.load_versions(context, channel="devel"),
            )
            self.versions = vs_r | vs_d

        if package_name not in self.versions:
            msg = f"{context}: Bioconductor package '{package_name}' does not exist"
            raise ValidationError(msg)

        log.info(f"Validated Bioconductor package for {context}: {package_name} {self.versions[package_name]}")

    async def load_versions(self, context: str, *, channel: Literal["release", "devel"]) -> dict[str, str]:
        """Load all package versions.

        Bioconductor publishes every package and version in one DCF file, so this needs one request.
        """
        try:
            response = await self.client.get(BIOC_VIEWS_URLS[channel])
        except httpx2.HTTPError as e:
            msg = f"{context}: Failed to fetch the Bioconductor {channel} package list: {e}"
            raise ValidationError(msg) from e
        if response.status_code != httpx2.codes.OK:
            msg = f"{context}: Failed to fetch the Bioconductor {channel} package list (error {response.status_code})"
            raise ValidationError(msg)
        return dict(RE_BIOC_VERSION.findall(response.text))


def check_image(img_path: Path) -> None:
    """Validates that the image exists and that it is either a SVG or fits into the 512x512 bounding box."""
    if not img_path.exists():
        msg = f"Image does not exist: {img_path}"
        raise ValidationError(msg)
    if img_path.suffix == ".svg":
        return
    with Image.open(img_path) as img:
        width, height = img.size
    if not ((width == IMAGE_SIZE and height <= IMAGE_SIZE) or (width <= IMAGE_SIZE and height == IMAGE_SIZE)):
        msg = dedent(
            f"""\
            When validating {img_path}: Image must fit in a {IMAGE_SIZE}x{IMAGE_SIZE}px bounding box
            and one dimension must be exactly {IMAGE_SIZE} px.
            Actual dimensions (width, height): ({width}, ({height}))."
            """
        )
        raise ValidationError(msg)


class DomainBasedRateLimiterRepository(AbstractRateLimiterRepository):
    """Apply separate rate limits per domain, shared across subdomains (e.g. all of `*.readthedocs.io`)."""

    @override
    def get_identifier(self, request: httpx2.Request) -> str:
        # shortcut: last two labels, so `*.co.uk`-style hosts would share one limit; fine for the hosts we check
        return ".".join(request.url.host.rsplit(".", 2)[-2:])

    @override
    def create(self, request: httpx2.Request) -> AiolimiterAsyncLimiter:
        return AiolimiterAsyncLimiter.create(Rate.create(magnitude=10))


def core_ranks(
    order_file: Path, pkgs: Mapping[str, ScverseEcosystemPackages]
) -> tuple[Mapping[str, int], Sequence[ValidationError]]:
    """Rank core packages by their position in `core-order.yml`, checking it lists exactly them."""
    order: Sequence[str] = yaml.safe_load(order_file.read_text())
    core = {pkg_id for pkg_id, meta in pkgs.items() if meta.get("category") in CORE_ORDER_CATEGORIES}
    errors = [
        ValidationError(f"{order_file.name}: {sorted(wrong)} {problem}")
        for problem, wrong in [
            ("are core packages but unlisted; add them where they should appear", core - set(order)),
            ("are listed but not core packages", set(order) - core),
        ]
        if wrong
    ]
    return {pkg_id: i for i, pkg_id in enumerate(order)}, errors


@dataclass
class Checker:
    schema_file: Traversable
    registry_dir: Path
    _: KW_ONLY
    github_token: str | None = None

    def __post_init__(self) -> None:
        self.schema = json.loads(self.schema_file.read_bytes())
        self.core_order_file = self.registry_dir.parent / "core-order.yml"

        # Create HTTP client with retry configuration using httpx_retries transport
        transport: httpx2.AsyncBaseTransport = AsyncMultiRateLimitedTransport.create(
            repository=DomainBasedRateLimiterRepository()
        )
        transport = RetryTransport(transport, Retry(total=3, backoff_factor=2))
        # ReadTheDocs blocks requests with the default httpx user-agent; use a browser UA so
        # that link checks reflect what a human visitor would actually experience.
        self.client = httpx2.AsyncClient(
            follow_redirects=True,
            timeout=30.0,
            transport=transport,
            headers={"User-Agent": "Mozilla/5.0 (compatible; scverse-ecosystem-checker/1.0)"},
        )

        # using different link checkers,
        # because each of them may point to the same URL and this wouldn't qualify as duplicate
        self.check_home = LinkChecker(self.client, name="home")
        self.check_docs = LinkChecker(self.client, name="docs")
        self.check_tutorial = LinkChecker(self.client, name="tutorial")
        self.check_binding = LinkChecker(self.client, name="binding")
        self.check_inventory = InventoryChecker(self.client)

        self.check_gh_users = GitHubUserValidator(self.client, self.github_token)
        self.check_pypi = PyPIValidator(self.client)
        self.check_conda = CondaValidator(self.client)
        self.check_cran = CRANValidator(self.client)
        self.check_bioc = BioconductorValidator(self.client)

    async def validate_packages(self) -> tuple[Mapping[str, Sequence[Exception]], Sequence[ScverseEcosystemPackages]]:
        """Find all package `meta.yaml` files in the registry dir and yield package records."""

        errors: dict[str, Sequence[ValidationError]] = {}
        pkgs: dict[str, ScverseEcosystemPackages] = {}

        async with self.client:
            async for check in asyncio.as_completed(
                self.check_package(meta_path)
                for meta_path in sorted(self.registry_dir.rglob("meta.yaml"), key=lambda x: x.parent.name)
            ):
                pkg_id, tmp_meta, pkg_errors = await check
                errors[pkg_id] = pkg_errors
                pkgs[pkg_id] = tmp_meta

        # order: first core packages by `core-order.yml`, then ecosystem packages alphabetically
        ranks, errors[self.core_order_file.name] = core_ranks(self.core_order_file, pkgs)
        for e in errors[self.core_order_file.name]:
            log.error(e, extra={"file": self.core_order_file})
        order = sorted(pkgs, key=lambda p: (ranks.get(p, len(ranks)), p.casefold(), p))
        return errors, [pkgs[pkg_id] for pkg_id in order]

    async def validate_package(self, meta_file: Path) -> list[ValidationError]:
        """Validate a single package's `meta.yaml`."""
        async with self.client:
            _, _, errors = await self.check_package(meta_file)
        return errors

    async def check_package(self, meta_file: Path) -> tuple[str, ScverseEcosystemPackages, list[ValidationError]]:
        pkg_id = meta_file.parent.name
        with meta_file.open() as f:
            tmp_meta = cast("ScverseEcosystemPackages", yaml.load(f, yaml.SafeLoader))

        pkg_errors: list[ValidationError] = []
        try:
            jsonschema.validate(tmp_meta, self.schema)
        except jsonschema.ValidationError as e:
            msg = f"{pkg_id}: Failed to validate meta.yaml: {e}"
            log.error(msg, extra={"file": meta_file})
            pkg_errors.append(ValidationError(msg))

        # Check logo (if available) and make path relative to root of registry
        if "logo" in tmp_meta:
            img_path = self.registry_dir / pkg_id / tmp_meta["logo"]
            try:
                check_image(img_path)
            except ValidationError as e:
                log.error(e, extra={"file": meta_file})
                pkg_errors.append(e)
            tmp_meta["logo"] = str(img_path)

        log.info(f"Validating {pkg_id}")
        async for check in asyncio.as_completed(self.http_checks(pkg_id, tmp_meta)):
            try:
                await check
            except ValidationError as e:
                log.error(e, extra={"file": meta_file})
                pkg_errors.append(e)

        if version := self.released_version(tmp_meta):
            tmp_meta["version"] = version
        # Publish a concrete inventory URL even where meta.yaml leaves it to be derived.
        if root := self.check_inventory.roots.get(pkg_id):
            tmp_meta["inventory"] = root

        return pkg_id, tmp_meta, pkg_errors

    def released_version(self, tmp_meta: ScverseEcosystemPackages) -> str | None:
        """Return the version the package's index reports, preferring the primary install target."""
        if not (install := tmp_meta.get("install")):
            return None
        if name := install.get("pypi"):
            return self.check_pypi.versions.get(name)
        if spec := install.get("conda"):
            return self.check_conda.versions.get(spec)
        if name := install.get("cran"):
            return self.check_cran.versions.get(name)
        if name := install.get("bioconductor"):
            return self.check_bioc.versions.get(name)
        return None

    def http_checks(self, pkg_id: str, tmp_meta: ScverseEcosystemPackages) -> Generator[Awaitable[None]]:
        # Check and register all links
        yield self.check_home(tmp_meta["project_home"], pkg_id)
        yield self.check_docs(tmp_meta["documentation_home"], pkg_id)
        if url := tmp_meta.get("tutorials_home"):
            yield self.check_tutorial(url, pkg_id)
        for binding in tmp_meta.get("bindings", []):
            yield self.check_binding(binding["url"], pkg_id)
        if candidates := inventory_candidates(tmp_meta):
            yield self.check_inventory(candidates, pkg_id)

        # Validate GitHub usernames in contact field
        if usernames := tmp_meta.get("contact"):
            yield self.check_gh_users(usernames, pkg_id)

        # Validate install packages
        if install_info := tmp_meta.get("install"):
            if pypi_name := install_info.get("pypi"):
                yield self.check_pypi(pypi_name, pkg_id)
            if conda_name := install_info.get("conda"):
                yield self.check_conda(conda_name, pkg_id)
            if cran_name := install_info.get("cran"):
                yield self.check_cran(cran_name, pkg_id)
            if bioconductor_name := install_info.get("bioconductor"):
                yield self.check_bioc(bioconductor_name, pkg_id)


def make_output(
    packages: Iterable[ScverseEcosystemPackages],
    *,
    outdir: Path | None = None,
) -> None:
    """Create the output directory.

    If outdir is not set, don't copy anything, just print the JSON to stdout

    Structure:
    outdir
       - ecosystem.json  # contains package metadata
       - packagexxx/icon.svg  # original icon filenames under a folder for each package.
       - packageyyy/icon.png
    """
    packages_rel: list[ScverseEcosystemPackages] = []
    for pkg in packages:
        pkg_rel = pkg.copy()
        if logo := pkg.get("logo"):
            img_srcpath = Path(logo)
            img_localpath = Path(img_srcpath.parent.name) / img_srcpath.name
            pkg_rel["logo"] = str(img_localpath)
            if outdir:
                img_outpath = outdir / img_localpath
                img_outpath.parent.mkdir()
                shutil.copy(img_srcpath, img_outpath)
        packages_rel.append(pkg_rel)

    if outdir:
        with (outdir / "packages.json").open("w") as f:
            json.dump(packages_rel, f)
    else:
        json.dump(packages_rel, sys.stdout, indent=2)


COMMENT_MARKER = "<!-- validate-registry -->"


def comment_pr(pr_number: int, pkg_id: str, pkg_errors: Sequence[Exception], *, github_token: str | None) -> None:
    """Post or update a comment with the errors of the package that PR `pr_number` adds.

    A comment is only created when there are errors, but an existing one is updated once they are fixed.
    """
    auth = Auth.Token(github_token) if github_token else None
    pr = Github(auth=auth).get_repo(os.environ["GITHUB_REPOSITORY"]).get_pull(pr_number)

    if pkg_errors:
        body = f"### ❌ Validation errors for `{pkg_id}`\n\n" + "\n\n".join(f"~~~\n{e}\n~~~" for e in pkg_errors)
    else:
        body = f"### ✅ `{pkg_id}` passes validation"
    body = f"{COMMENT_MARKER}\n{body}"

    if comment := next((c for c in pr.get_issue_comments() if c.body.startswith(COMMENT_MARKER)), None):
        comment.edit(body)
    elif pkg_errors:
        pr.create_issue_comment(body)


class Args(argparse.Namespace):
    registry_dir: Path
    outdir: Path | None
    package: Path | None
    comment_pr: int | None


def main(args: Sequence[str] | None = None) -> None:
    """Main entry point for the validate-registry command."""
    setup_logging()
    if args is None:
        args = sys.argv[1:]

    parser = argparse.ArgumentParser(
        prog="validate-registry",
        description=(
            "Validate packages' meta.yaml and generate an output directory "
            "with json/images to be uploaded on github pages."
        ),
    )
    parser.add_argument(
        "--registry-dir",
        type=Path,
        # HERE is <root>/scripts/src/ecosystem_scripts/, so go up 3 levels
        default=HERE.parent.parent.parent / "packages",
        help="Path to the registry directory containing package meta.yaml files",
    )
    parser.add_argument("--outdir", type=Path, help="outdir that will contain the data to be uploaded on github pages")
    parser.add_argument(
        "--package",
        type=Path,
        help="only validate this meta.yaml, skipping cross-package checks (duplicate links, core-order.yml)",
    )
    parser.add_argument(
        "--comment-pr",
        type=int,
        help="post or update a comment with the --package's errors on this PR (in $GITHUB_REPOSITORY)",
    )

    parsed_args = parser.parse_args(args, Args())
    if parsed_args.comment_pr is not None and parsed_args.package is None:
        parser.error("--comment-pr requires --package")
    if not parsed_args.registry_dir.is_dir():
        msg = f"Invalid Registry directory: {parsed_args.registry_dir}"
        raise ValueError(msg)

    schema_file = files("ecosystem_scripts").joinpath("schema.json")
    github_token = os.environ.get("GITHUB_TOKEN")
    if parsed_args.outdir is not None:
        parsed_args.outdir.mkdir(parents=True)

    log.info("Starting validation")
    checker = Checker(schema_file, parsed_args.registry_dir, github_token=github_token)
    if parsed_args.package is not None:
        pkg_errors = asyncio.run(checker.validate_package(parsed_args.package))
        if parsed_args.comment_pr is not None:
            comment_pr(parsed_args.comment_pr, parsed_args.package.parent.name, pkg_errors, github_token=github_token)
        sys.exit(1 if pkg_errors else 0)

    errors, packages = asyncio.run(checker.validate_packages())
    if any(errors.values()):
        log.error("Validation error occured in at least one package. Exiting.")
        sys.exit(1)
    else:
        make_output(packages, outdir=parsed_args.outdir)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
