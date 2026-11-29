import logging
import re
import typing as t

import semver
from packaging.version import Version

from ..lib import OPERATORS_SCHEMA
from ..lib.errors import CheckerFetchError, CheckerQueryError
from ..lib.externaldata import ExternalBase, ExternalGitRef, ExternalGitRepo
from ..lib.releaselinks import api_release_url, github_release_api_url
from ..lib.utils import (
    FallbackVersion,
    VersionComparisonError,
    expand_version_constraints,
    filter_versioned_items,
    git_ls_remote,
)
from . import Checker

log = logging.getLogger(__name__)

REF_TAG_PREFIX = "refs/tags/"
REF_TAG_LW_SUFFIX = "^{}"


class TagWithVersion(t.NamedTuple):
    commit: str
    tag: str
    annotated: bool
    version: str

    @classmethod
    def parse_version(cls, version: str):
        return FallbackVersion(version)

    @property
    def parsed_version(self):
        return self.parse_version(self.version)

    def __lt__(self, other):
        if self.tag == other.tag:
            return self.annotated and not other.annotated
        return self.parsed_version < other.parsed_version

    def __le__(self, other):
        return self == other or self < other

    def __gt__(self, other):
        if self.tag == other.tag:
            return not self.annotated and other.annotated
        return self.parsed_version > other.parsed_version

    def __ge__(self, other):
        return self == other or self > other


class TagWithSemver(TagWithVersion):
    @classmethod
    def parse_version(self, version: str):
        return semver.VersionInfo.parse(version)


TAG_VERSION_SCHEMES = {
    "loose": TagWithVersion,
    "semantic": TagWithSemver,
}


class GitChecker(Checker):
    PRIORITY = 95
    CHECKER_DATA_TYPE = "git"
    CHECKER_DATA_SCHEMA = {
        "type": "object",
        "properties": {
            "tag-pattern": {"type": "string", "format": "regex"},
            "versions": OPERATORS_SCHEMA,
            "version-scheme": {
                "type": "string",
                "enum": list(TAG_VERSION_SCHEMES),
            },
            "sort-tags": {"type": "boolean"},
        },
    }
    SUPPORTED_DATA_CLASSES = [ExternalGitRepo]

    @classmethod
    def should_check(cls, external_data: ExternalBase):
        return isinstance(external_data, ExternalGitRepo)

    async def validate_checker_data(self, external_data: ExternalBase):
        if external_data.checker_data.get("type") == self.CHECKER_DATA_TYPE:
            return await super().validate_checker_data(external_data)
        return None

    async def check(self, external_data: ExternalBase):
        assert self.should_check(external_data)
        assert isinstance(external_data, ExternalGitRepo)
        external_data.new_release_url = None
        if external_data.checker_data.get("type") == self.CHECKER_DATA_TYPE:
            await self._check_has_new(external_data)
            await self._set_release_url(external_data)
            return None
        return await self._check_still_valid(external_data)

    async def _set_release_url(self, external_data: ExternalGitRepo):
        new = external_data.new_version
        if not new or not new.tag:
            return
        api_url = github_release_api_url(new.url, new.tag)
        if not api_url:
            return
        try:
            payload = await self._get_json(api_url)
        except (CheckerQueryError, CheckerFetchError) as err:
            log.debug("Could not look up release for %s: %s", new.tag, err)
            return
        external_data.new_release_url = api_release_url(
            api_url, payload, tag=new.tag, asset_url=None, repository_url=new.url
        )

    @classmethod
    async def _check_has_new(cls, external_data: ExternalGitRepo):
        tag_re = cls._get_pattern(external_data.checker_data, "tag-pattern", 1)
        if tag_re is None:
            tag_re = re.compile(r"^(?:[vV])?((?:\d+\.)+\d+)$")

        version_scheme = external_data.checker_data.get("version-scheme", "loose")
        tag_cls = TAG_VERSION_SCHEMES[version_scheme]
        sort_tags = external_data.checker_data.get("sort-tags", True)
        current_tag = external_data.current_version.tag
        current_match = tag_re.match(current_tag) if current_tag else None
        if current_match:
            current_version = current_match.group(1 if tag_re.groups else 0)
            try:
                tag_cls.parse_version(current_version)
            except (ValueError, TypeError):
                pass
            else:
                external_data.current_version = external_data.current_version._replace(
                    version=current_version
                )

        constraints = [
            (o, tag_cls.parse_version(v))
            for o, v in expand_version_constraints(
                external_data.checker_data.get("versions", {})
            )
        ]

        matching_tags = []
        refs = await git_ls_remote(external_data.current_version.url)
        for ref, commit in refs.items():
            if not ref.startswith(REF_TAG_PREFIX):
                continue
            tag = ref[len(REF_TAG_PREFIX) :]
            if tag.endswith(REF_TAG_LW_SUFFIX):
                annotated = False
                tag = tag[: -len(REF_TAG_LW_SUFFIX)]
            else:
                annotated = True
            tag_match = tag_re.match(tag)
            if not tag_match:
                continue
            version = tag_match.group(1 if tag_re.groups else 0)

            try:
                tag_cls.parse_version(version)
            except (ValueError, TypeError):
                log.error(
                    "Tag '%s' matched pattern '%s' but version '%s' is invalid for "
                    "the chosen version-scheme '%s'.",
                    tag,
                    tag_re.pattern,
                    version,
                    version_scheme,
                )
                continue

            matching_tags.append(tag_cls(commit, tag, annotated, version))

        if constraints:
            sorted_tags = filter_versioned_items(
                matching_tags,
                constraints=constraints,
                to_version=lambda t: t.parsed_version,
                sort=sort_tags,
            )
            if matching_tags and not sorted_tags:
                log.info(
                    "No update for %s: versions %s exclude every tag of %s "
                    "matching '%s' (newest %s); check versions if an update "
                    "was expected",
                    external_data.current_version.commit
                    or external_data.current_version.tag,
                    external_data.checker_data["versions"],
                    external_data.current_version.url,
                    tag_re.pattern,
                    max(matching_tags).tag,
                )
                external_data.state |= external_data.State.LATEST
                return
        elif sort_tags:
            sorted_tags = sorted(matching_tags)
        else:
            sorted_tags = matching_tags

        try:
            latest_tag = sorted_tags[-1]
        except IndexError as err:
            raise CheckerQueryError(
                f"{external_data.current_version.url} has no tags matching "
                f"'{tag_re.pattern}'"
            ) from err

        if sort_tags and current_tag and latest_tag.tag != current_tag:
            try:
                if current_match:
                    newer = latest_tag.parsed_version > tag_cls.parse_version(
                        current_match.group(1 if tag_re.groups else 0)
                    )
                # An unmatched tag has no pattern-defined version. Compare
                # complete tags strictly rather than guessing an extraction.
                elif version_scheme == "loose":
                    newer = Version(latest_tag.tag) > Version(current_tag)
                else:
                    newer = semver.VersionInfo.parse(
                        re.sub(r"^[vV]", "", latest_tag.tag)
                    ) > semver.VersionInfo.parse(re.sub(r"^[vV]", "", current_tag))
            except (ValueError, TypeError, VersionComparisonError):
                newer = False
            if not newer:
                log.info(
                    "Skipping tag %s: not demonstrably newer than current tag %s",
                    latest_tag.tag,
                    current_tag,
                )
                current_tags = [tag for tag in sorted_tags if tag.tag == current_tag]
                if not current_tags:
                    return
                latest_tag = max(current_tags)

        new_version = ExternalGitRef(
            url=external_data.current_version.url,
            commit=latest_tag.commit,
            tag=latest_tag.tag,
            branch=None,
            version=latest_tag.version,
            timestamp=None,
        )
        external_data.selected_tag_object = refs.get(
            f"{REF_TAG_PREFIX}{latest_tag.tag}"
        )
        external_data.set_new_version(new_version)

    @staticmethod
    async def _check_still_valid(external_data: ExternalGitRepo):
        if (
            external_data.current_version.commit is not None
            and external_data.current_version.tag is None
            and external_data.current_version.branch is None
        ):
            log.info(
                "Skipping source %s, commit is specified, but neither tag nor branch",
                external_data.filename,
            )
            return

        if external_data.current_version.commit is None:
            log.info(
                "Skipping source %s, not pinned to commit",
                external_data.filename,
            )
            return

        try:
            remote_version = await external_data.current_version.fetch_remote()
        except CheckerFetchError:
            external_data.state |= external_data.State.BROKEN
            raise

        external_data.set_new_version(remote_version, is_update=False)
