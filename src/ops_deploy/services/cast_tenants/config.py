"""The host's config, one site's record and the orders the agent takes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.git_source import CommitSha
from ops_deploy.helpers.traefik import Hostname
from ops_deploy.services._metrics_httpd import HttpdReleaseFields
from ops_deploy.services.mediahelm.deploy import KEY as MEDIAHELM_SECRET
from ops_deploy.services.mediahelm.deploy import GroupName
from ops_deploy.services.metrics_endpoint.common import Bind, EndpointConfig, Package, PlainPath, Port, UrlPath

# pydantic's ``$`` matches at the very end only, not before a line break.
SLUG_PATTERN = r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$"
# Names a customer must not get: they read like an address of the provider.
RESERVED_SLUGS = frozenset(
    {
        "abuse",
        "account",
        "accounts",
        "admin",
        "api",
        "app",
        "assets",
        "auth",
        "billing",
        "blog",
        "cdn",
        "cms",
        "dashboard",
        "dev",
        "docs",
        "download",
        "downloads",
        "feed",
        "feeds",
        "ftp",
        "help",
        "hilfe",
        "hostmaster",
        "imap",
        "impressum",
        "konto",
        "legal",
        "login",
        "mail",
        "media",
        "news",
        "ns1",
        "ns2",
        "pdcst",
        "pop",
        "postmaster",
        "preview",
        "root",
        "security",
        "shop",
        "signup",
        "smtp",
        "sso",
        "staging",
        "static",
        "stats",
        "status",
        "support",
        "webmail",
        "webmaster",
        "www",
    }
)
# No control characters: values travel on command lines and into log lines.
_PLAIN = r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]*$"

Slug = Annotated[StrictStr, Field(pattern=SLUG_PATTERN)]
# A UUID. Tells a site from another one that has its name before or after it.
SiteId = Annotated[StrictStr, Field(pattern=r"^([0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})?$")]
Title = Annotated[StrictStr, Field(min_length=1, max_length=200, pattern=_PLAIN)]
# Mail addresses as the management site and the podcast sites check them: Django's EmailValidator, without quoted
# names, IP addresses and "localhost", which the management site does not take either.
_ATOM = r"[-!#$%&'*+/=?^_`{}|~0-9A-Z]+"
_LETTER = "a-z\u00a1-\uffff"
_EMAIL = re.compile(
    rf"{_ATOM}(\.{_ATOM})*@"
    rf"[{_LETTER}0-9](?:[{_LETTER}0-9-]{{0,61}}[{_LETTER}0-9])?"
    rf"(?:\.(?!-)[{_LETTER}0-9-]{{1,63}}(?<!-))*"
    rf"\.(?!-)(?:[{_LETTER}-]{{2,63}}|xn--[a-z0-9]{{1,59}})(?<!-)",
    re.IGNORECASE,
)


def _mail_address(value: str) -> str:
    if not _EMAIL.fullmatch(value):
        raise ValueError("this is no mail address")
    return value


Email = Annotated[StrictStr, Field(max_length=254), AfterValidator(_mail_address)]
Language = Literal["de", "en"]
DEFAULT_TIME_ZONE = "Europe/Berlin"

# Goes into the environment file of the site, which knows no quotes.
TimeZone = Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9_+/-]{1,64}$")]
Theme = Literal["bootstrap5", "react", "vue", "svelte", "webcomponents", "plain"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Order(_Model):
    """One order, from the agent's queue or typed by an operator. Everything is checked here again."""

    # The queue may add fields that this version does not know.
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    kind: Literal["create", "import", "remove", "suspend", "resume", "export"]
    # Number of the order in the queue. The file of an export is named after it.
    id: Annotated[StrictInt, Field(ge=1)] | None = None
    slug: Slug
    # Empty: from a management site that has no numbers for its podcasts yet, or typed by hand.
    site_id: SiteId = ""
    title: Title
    language: Language
    theme: Theme
    email: Email
    feed_url: Annotated[StrictStr, Field(max_length=2000)] | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=100_000)] | None = None
    test: StrictBool = False

    @field_validator("slug")
    @classmethod
    def _slug_free(cls, value: str) -> str:
        # Two hyphens in third place mark an encoded name (xn--).
        if value in RESERVED_SLUGS or value[2:4] == "--":
            raise ValueError("this name is reserved")
        return value

    @field_validator("title")
    @classmethod
    def _title_visible(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the title is empty")
        return value

    @field_validator("feed_url")
    @classmethod
    def _web_address(cls, value: str | None) -> str | None:
        if value is not None and not re.match(r"^https?://[^\s\x00-\x1f\x7f]+\Z", value):
            raise ValueError("the feed address must start with http:// or https://")
        return value

    @model_validator(mode="after")
    def _import_has_feed(self) -> Order:
        if self.kind == "import" and self.feed_url is None:
            raise ValueError("an import needs a feed address")
        return self

    @model_validator(mode="after")
    def _export_has_number(self) -> Order:
        if self.kind == "export" and self.id is None:
            raise ValueError("an export needs the number of its order")
        return self


# In the environment file of a site, which knows no quotes, and in an HTTP header.
VOXHELM_TOKEN = r"[A-Za-z0-9._~+/=-]{16,512}"


class VoxhelmConfig(_Model):
    """Transcripts at the click of a button: what every site gets, besides the key that all of them share."""

    # Origin of a Voxhelm.
    api_base: Annotated[StrictStr, Field(max_length=200)]
    model: Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")] = "cohere"
    # Place in Voxhelm's queue.
    priority: Literal["low", "normal", "high"] = "low"
    # What one site gets in a day.
    transcripts_per_day: Annotated[int, Field(ge=1, le=1000)] = 5
    hours_per_day: Annotated[float, Field(gt=0, le=1000)] = 8
    # And all sites together.
    transcripts_per_day_all_sites: Annotated[int, Field(ge=1, le=100_000)] = 20

    @field_validator("api_base")
    @classmethod
    def _origin(cls, value: str) -> str:
        url = urlsplit(value)
        if f"{url.scheme}://{url.netloc}" != value or not re.fullmatch(r"[A-Za-z0-9.:-]+", url.netloc):
            raise ValueError("Voxhelm's address must be an origin such as https://voxhelm.example.com")
        # The key and the audio of drafts travel with every request. Tailscale encrypts what goes to its own names.
        private = url.hostname in {"127.0.0.1", "localhost"} or str(url.hostname).endswith(".ts.net")
        if url.scheme != "https" and not (url.scheme == "http" and private):
            raise ValueError("Voxhelm's address must use https")
        return value


class HostVoxhelm(VoxhelmConfig):
    """The same on the host, where the key has a file of its own."""

    # Tells one key from another, so that a new key reaches the existing sites. Says nothing about the key.
    key_mark: Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]


class MediahelmAccess(_Model):
    """Photos and videos are converted by a Mediahelm: where it is, and the group of sites that it knows these as."""

    # Origin of a Mediahelm.
    api_base: Annotated[StrictStr, Field(max_length=200)]
    # Each site is ``<group>.<number of the site>`` there, with a key that follows from the secret of the group.
    group: GroupName

    @field_validator("api_base")
    @classmethod
    def _origin(cls, value: str) -> str:
        url = urlsplit(value)
        # The key and the photos of drafts and private sites travel with every request.
        if f"https://{url.netloc}" != value or not re.fullmatch(r"[A-Za-z0-9.:-]+", url.netloc):
            raise ValueError("Mediahelm's address must be an origin such as https://mediahelm.example.com")
        return value


class HostMediahelm(MediahelmAccess):
    """The same on the host, where the secret has a file of its own."""

    # Tells one secret from another, so that new keys reach the existing sites. Says nothing about the secret.
    secret_mark: Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]


class HostSettings(_Model):
    """``/etc/cast-tenants/config.json``: what the ``cast-tenants`` command needs to know about the host."""

    domain: Hostname
    # Commits of the shared cast_hosting release and of the ops-deploy that sets up sites.
    release: CommitSha
    tool: CommitSha
    cert_resolver: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
    # Sites get the ports from here on, one each.
    port_base: Annotated[int, Field(ge=1026, le=64000)] = 20000
    max_tenants: Annotated[int, Field(ge=1, le=1000)] = 200
    threads: Annotated[int, Field(ge=1, le=64)] = 4
    memory_max: Annotated[str, Field(pattern=r"^[1-9][0-9]*[MG]$")] = "768M"
    # Sites in shared mode: how many run at the same time, and how many quiet seconds until one sleeps.
    shared_max_awake: Annotated[int, Field(ge=1, le=1000)] = 60
    shared_idle: Annotated[int, Field(ge=1)] = 120
    # Let's Encrypt gives a registered domain 50 new names in 7 days, all its other names included.
    new_names_per_week: Annotated[int, Field(ge=1, le=50)] = 40
    # The 32 raw bytes of the Ed25519 key in base64; the private half stays with the site that signs.
    login_public_key: str
    agent_url: str
    # None: no site has access to Voxhelm.
    voxhelm: HostVoxhelm | None = None
    # None: every site scales its photos itself.
    mediahelm: HostMediahelm | None = None

    @field_validator("login_public_key")
    @classmethod
    def _ed25519(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("login_public_key must be base64") from None
        if len(raw) != 32:
            raise ValueError("login_public_key must hold 32 bytes")
        return value

    @field_validator("agent_url")
    @classmethod
    def _agent_origin(cls, value: str) -> str:
        return check_agent_url(value)

    @property
    def account_url(self) -> str:
        """The customer's account on the management site, for the way back from the CMS of every site.

        The overview, not the page of the one podcast: that is numbered, and no order says its number. The
        management site itself leads on to the German page. Empty, so no link, for an address on the host itself,
        where no customer gets.
        """

        return f"{self.agent_url}/dashboard/" if self.agent_url.startswith("https:") else ""

    @property
    def busy_port(self) -> int:
        """Next to the ports of the sites: answers for those that do not."""

        return self.port_base - 1

    @property
    def packages_port(self) -> int:
        """Next to that: sends the packages with whole sites to their owners."""

        return self.port_base - 2

    @property
    def digest(self) -> str:
        """Changes when an existing site has to be brought up to date."""

        # Only the parents of sites in shared mode read the first two; the deploy restarts them. The third one is not
        # for the sites.
        others: dict[str, Any] = {"shared_max_awake": True, "shared_idle": True}
        others["voxhelm"] = {"transcripts_per_day_all_sites"}
        return hashlib.sha256(self.model_dump_json(exclude=others).encode()).hexdigest()[:16]


def check_agent_url(value: str) -> str:
    """An origin; the token travels in clear text only to this machine itself."""

    url = urlsplit(value)
    if f"{url.scheme}://{url.netloc}" != value or not url.hostname or "@" in url.netloc:
        raise ValueError("the agent's address must be an origin such as https://example.com")
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost"}):
        raise ValueError("the agent's address must use https")
    return value


INTERRUPTED = "interrupted"
# The same, but it is ``cast-tenants report`` that has not come to its end: nobody watches it, so it goes on by itself.
NUMBERING = "numbering"
# Whether a site was private before a restore; empty: no restore is under way.
Restored = Literal["", "public", "private", "unknown"]


class Tenant(_Model):
    """One site's record on the host, written before anything of it exists and removed last."""

    slug: Slug
    port: Annotated[int, Field(ge=1024, le=65535)]
    title: Title
    language: Language
    # Another one only for a site from a package.
    time_zone: TimeZone = DEFAULT_TIME_ZONE
    theme: Theme
    # Checked when it was ordered. A record that cannot be read would stop the work for all sites.
    email: Annotated[StrictStr, Field(max_length=254, pattern=_PLAIN)]
    # Only sites that were ordered as a test may ever be removed.
    test: StrictBool
    # A copy of the release's parent process instead of a service of its own (``cast-tenants mode``).
    shared: StrictBool = False
    # Closed to visitors until it is resumed: a notice instead of the site, no process, everything else kept.
    suspended: StrictBool = False
    # For a package that is not in yet: account and database, but neither a service nor a route, because everybody
    # could load the files of its drafts before their rows are there. Only the same import or ``remove`` goes on.
    importing: StrictBool = False
    # Set up by a restore under another name, only to look at. Its dates are as old as the backup: what was called off
    # since would go online. So nothing happens on it by itself (no dates, no transcripts, and no mails, should sites
    # get them), and it can always be removed. Only ``cast-tenants activate`` changes that. The photos that somebody
    # looks at are converted there too.
    check_copy: StrictBool = False
    # While a restore exchanges the files of the site: the directory below ``replaced`` for the former ones. Whatever
    # sets the site up looks first which files are there (``backup.settle``).
    replacing: Annotated[StrictStr, Field(pattern=r"^([a-z0-9-]+-[0-9]{8}T[0-9]{6})?$")] = ""
    # The files are those of a backup, and who was let in then has not been shut out yet (``access.py``). Until that is
    # done nothing starts or opens the site. The value says whether the site was private at last.
    restored: Restored = ""
    # HostSettings.digest of the last complete setup; empty: never finished; INTERRUPTED: a later run, or the
    # suspension of a site in any state, has not come to its end, and the next update finishes it.
    # NUMBERING: the next report does.
    applied: str = ""

    @model_serializer(mode="wrap")
    def _as_before(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A tool from before these fields refuses them. For a suspended site and an unfinished import that is right:
        # it would open them. A copy to look at would publish, an unfinished exchange become an empty site, and
        # an unfinished restore let in again who was shut out.
        data: dict[str, Any] = handler(self)
        usual: dict[str, Any] = {"shared": False, "suspended": False, "importing": False, "check_copy": False}
        usual |= {"replacing": "", "restored": "", "time_zone": DEFAULT_TIME_ZONE}
        return {key: value for key, value in data.items() if key not in usual or value != usual[key]}

    @property
    def user(self) -> str:
        # Not the slug: a Linux user name has 32 characters at most, prefix included.
        return f"cast-{self.port}"

    @property
    def unit(self) -> str:
        return f"cast-tenant-{self.slug}"

    @property
    def import_unit(self) -> str:
        # Also for its export and for the import of a package: the lock of the site lets in one at a time.
        # No slug turns this into the name of another site's service.
        return f"cast-import-{self.slug}"

    @property
    def conversions_unit(self) -> str:
        return f"cast-conversions-{self.slug}"

    def host(self, settings: HostSettings) -> str:
        return f"{self.slug}.{settings.domain}"

    def url(self, settings: HostSettings) -> str:
        return f"https://{self.host(settings)}"


class SourceDir(_Model):
    """A checked-out commit on the controller."""

    path: Path
    commit: CommitSha


class StatusEndpointConfig(EndpointConfig, HttpdReleaseFields):
    """Serves the status report to the monitoring; its password is the secret ``endpoint_password``."""

    # Part of CastTenantsConfig, which names the file; the deploy asks for the password.
    required_secret_keys: ClassVar[tuple[str, ...]] = ()
    service_name: ServiceName = "cast-tenants-status-endpoint"
    bind: Bind = "tailscale"
    port: Port
    path: UrlPath = "/.well-known/cast-tenants"
    auth_user: Annotated[str, Field(pattern=r"^[A-Za-z0-9._@-]{1,64}$")] = "nyxmon"
    htpasswd_dir: PlainPath = PurePosixPath("/etc/cast-tenants-status")
    packages: tuple[Package, ...] = ("apache2-utils",)


class CastTenantsConfig(BaseServiceConfig):
    """The hosting host: the shared release, the ``cast-tenants`` command and its agent."""

    required_secret_keys: ClassVar[tuple[str, ...]] = ("agent_token", "login_public_key")
    # Without the first the sites have no access to Voxhelm, without the second none to Mediahelm, and all else works.
    optional_secret_keys: ClassVar[tuple[str, ...]] = ("voxhelm_token", "mediahelm_site_secret")

    service_name: ServiceName = "cast_tenants"
    user: UnixUser = "root"
    site_path: PurePosixPath = PurePosixPath("/srv/cast-tenants")
    # cast_hosting and ops-deploy, both at a commit.
    source: SourceDir
    tool: SourceDir
    domain: Hostname
    cert_resolver: str = "letsencrypt"
    agent_url: str
    port_base: int = 20000
    max_tenants: int = 200
    threads: int = 4
    memory_max: str = "768M"
    shared_max_awake: int = 60
    shared_idle: int = 120
    # None: no report over HTTP; the report itself is always written.
    status: StatusEndpointConfig | None = None
    # Used only together with the secret ``voxhelm_token``.
    voxhelm: VoxhelmConfig | None = None
    # Used only together with the secret ``mediahelm_site_secret``, that of the group.
    mediahelm: MediahelmAccess | None = None

    @field_validator("site_path")
    @classmethod
    def _fixed_path(cls, value: PurePosixPath) -> PurePosixPath:
        # The command on the host finds everything below this directory.
        if value != PurePosixPath("/srv/cast-tenants"):
            raise ValueError("site_path is fixed")
        return value

    def settings(self, login_public_key: str, voxhelm_token: str = "", mediahelm_site_secret: str = "") -> HostSettings:
        voxhelm = None
        if self.voxhelm is not None and voxhelm_token:
            if not re.fullmatch(VOXHELM_TOKEN, voxhelm_token):
                raise ValueError("voxhelm_token has characters that no key has, or not enough of them")
            mark = hashlib.sha256(voxhelm_token.encode()).hexdigest()[:16]
            voxhelm = HostVoxhelm(**self.voxhelm.model_dump(), key_mark=mark)
        mediahelm = None
        if self.mediahelm is not None and mediahelm_site_secret:
            if not MEDIAHELM_SECRET.fullmatch(mediahelm_site_secret):
                raise ValueError("mediahelm_site_secret is none that `mediahelm new-key` prints")
            mark = hashlib.sha256(mediahelm_site_secret.encode()).hexdigest()[:16]
            mediahelm = HostMediahelm(**self.mediahelm.model_dump(), secret_mark=mark)
        return HostSettings(
            domain=self.domain,
            release=self.source.commit,
            tool=self.tool.commit,
            cert_resolver=self.cert_resolver,
            port_base=self.port_base,
            max_tenants=self.max_tenants,
            threads=self.threads,
            memory_max=self.memory_max,
            shared_max_awake=self.shared_max_awake,
            shared_idle=self.shared_idle,
            login_public_key=login_public_key,
            agent_url=self.agent_url,
            voxhelm=voxhelm,
            mediahelm=mediahelm,
        )
