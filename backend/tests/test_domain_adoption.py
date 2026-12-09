"""Adopting a domain Google Cloud already holds, and WHOIS privacy per TLD.

Two failures this pins down, both seen in production:

* ``mgplombier.fr`` could not be bought at all — ``.fr`` does not accept the
  ``REDACTED_CONTACT_DATA`` privacy WebDeploy always sent, and the registry
  rejects the whole order over it.
* a domain already registered in the project was never *adopted*: the step
  was skipped, so a name bought from the console kept resolving through the
  registrar's own nameservers while the site's records went into a Cloud DNS
  zone nothing pointed at.
"""

from google.cloud import domains_v1
from google.api_core import exceptions as gcp_exceptions

from config import Settings
from services.domain_service import DomainCheckResult, DomainService

ZONE_NS = ["ns-cloud-b1.googledomains.com", "ns-cloud-b2.googledomains.com"]
GOOGLE_NS = ["ns-cloud-e1.googledomains.com", "ns-cloud-e2.googledomains.com"]


def settings(**overrides) -> Settings:
    return Settings(PROJECT_ID="proj", _env_file=None, **overrides)


class FakeOperation:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error

    def result(self, timeout=None):
        if self._error:
            raise self._error
        return None


class FakeDomainsClient:
    """Stands in for ``DomainsClient``; records what it was asked to do."""

    def __init__(self, registration=None, configure_error: Exception | None = None) -> None:
        self._registration = registration
        self._configure_error = configure_error
        self.configured: list = []
        self.registered: list = []

    def get_registration(self, name=None):
        if self._registration is None:
            raise gcp_exceptions.NotFound(name or "")
        return self._registration

    def configure_dns_settings(self, request=None):
        self.configured.append(request)
        return FakeOperation(self._configure_error)

    def register_domain(self, request=None):  # pragma: no cover - must not run
        self.registered.append(request)
        return FakeOperation()


def registration(name_servers, *, google_dns=False):
    if google_dns:
        dns_settings = domains_v1.DnsSettings(
            google_domains_dns=domains_v1.DnsSettings.GoogleDomainsDns(
                name_servers=name_servers,
            ),
        )
    else:
        dns_settings = domains_v1.DnsSettings(
            custom_dns=domains_v1.DnsSettings.CustomDns(name_servers=name_servers),
        )
    return domains_v1.Registration(
        name="projects/proj/locations/global/registrations/mgplombier.fr",
        domain_name="mgplombier.fr",
        dns_settings=dns_settings,
    )


class StubService(DomainService):
    """A ``DomainService`` whose GCP calls are replaced by fakes."""

    def __init__(self, status="owned", *, client=None, zone_created=False, **overrides):
        super().__init__(settings(**overrides))
        self._status = status
        self._client = client if client is not None else FakeDomainsClient()
        self._zone_created = zone_created
        self.logs: list[str] = []

    def log(self, message: str) -> None:
        self.logs.append(message)

    def check_domain(self, domain):
        return DomainCheckResult(status=self._status, message=f"{domain}: {self._status}")

    def ensure_dns_zone(self, domain):
        return "mgplombier-fr-zone", list(ZONE_NS), self._zone_created

    def _get_domains_client(self):
        return self._client


# ── WHOIS privacy the registry will actually accept ──────────────────

def test_configured_privacy_is_kept_when_the_tld_accepts_it():
    svc = DomainService(settings())
    privacy = svc.resolve_privacy([
        domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA,
        domains_v1.ContactPrivacy.REDACTED_CONTACT_DATA,
    ])
    assert privacy == domains_v1.ContactPrivacy.REDACTED_CONTACT_DATA


def test_fr_falls_back_instead_of_being_rejected():
    """``.fr`` offers only public contact data — send that, not a 400."""
    svc = DomainService(settings())
    logs: list[str] = []
    privacy = svc.resolve_privacy(
        [domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA], log=logs.append,
    )
    assert privacy == domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA
    assert logs and "WHOIS" in logs[0]
    # The switch to public data is spelled out, not silent.
    assert "publi" in logs[0].lower()


def test_the_most_protective_supported_privacy_wins():
    svc = DomainService(settings(DOMAINS_CONTACT_PRIVACY="REDACTED_CONTACT_DATA"))
    privacy = svc.resolve_privacy([
        domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA,
        domains_v1.ContactPrivacy.PRIVATE_CONTACT_DATA,
    ])
    assert privacy == domains_v1.ContactPrivacy.PRIVATE_CONTACT_DATA


def test_an_unknown_support_list_changes_nothing():
    """No answer from the registry is not a reason to publish the contact."""
    svc = DomainService(settings())
    assert svc.resolve_privacy([]) == domains_v1.ContactPrivacy.REDACTED_CONTACT_DATA
    assert svc.resolve_privacy(None) == domains_v1.ContactPrivacy.REDACTED_CONTACT_DATA


def test_contact_settings_carry_the_resolved_privacy():
    contact = DomainService(settings())._contact_settings(
        [domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA],
    )
    assert contact.privacy == domains_v1.ContactPrivacy.PUBLIC_CONTACT_DATA
    # The contact itself is untouched by the fallback.
    assert contact.registrant_contact.postal_address.recipients == ["Best of Tours SAS"]


# ── Adopting a domain the project already holds ──────────────────────

def test_a_domain_bought_from_the_console_is_repointed_at_our_zone():
    client = FakeDomainsClient(registration(GOOGLE_NS, google_dns=True))
    svc = StubService(client=client)

    result = svc.adopt_domain("mgplombier.fr", log=svc.log)

    assert result.success and result.already_registered
    assert result.registry_updated is True
    assert result.warning == ""
    assert client.registered == []  # nothing was bought
    assert len(client.configured) == 1
    request = client.configured[0]
    assert list(request.dns_settings.custom_dns.name_servers) == ZONE_NS
    assert list(request.update_mask.paths) == ["custom_dns"]


def test_a_registry_already_on_our_zone_is_left_alone():
    client = FakeDomainsClient(registration([ns + "." for ns in ZONE_NS]))
    svc = StubService(client=client)

    result = svc.adopt_domain("mgplombier.fr", log=svc.log)

    assert result.success and result.registry_updated is False
    assert client.configured == []  # trailing dots are not a difference
    assert any("pointe déjà" in line for line in svc.logs)


def test_a_domain_registered_elsewhere_gets_nameservers_to_retype():
    """No Cloud Domains registration: the user sets the NS at their registrar."""
    client = FakeDomainsClient(registration=None)
    svc = StubService(client=client, zone_created=True)

    result = svc.adopt_domain("mgplombier.fr", log=svc.log)

    assert result.success and client.configured == []
    assert result.name_servers == ZONE_NS


def test_a_failed_repoint_warns_instead_of_killing_the_deployment():
    client = FakeDomainsClient(
        registration(GOOGLE_NS, google_dns=True),
        configure_error=RuntimeError("permission denied"),
    )
    svc = StubService(client=client)

    result = svc.adopt_domain("mgplombier.fr", log=svc.log)

    assert result.success is True
    assert result.registry_updated is False
    assert "permission denied" in result.warning
    assert all(ns in result.warning for ns in ZONE_NS)


# ── register_domain: adopt, buy, or simply carry on ──────────────────

def test_an_owned_domain_is_adopted_not_bought():
    client = FakeDomainsClient(registration(GOOGLE_NS, google_dns=True))
    svc = StubService("owned", client=client)

    result = svc.register_domain("mgplombier.fr", log=svc.log)

    assert result.success and result.already_registered
    assert client.registered == []
    assert len(client.configured) == 1


def test_an_unconfirmed_purchase_lets_the_deployment_continue():
    client = FakeDomainsClient()
    svc = StubService("available", client=client)

    result = svc.register_domain(
        "mgplombier.fr", purchase_confirmed=False, log=svc.log,
    )

    assert result.success is True
    assert client.registered == []
    assert "pas été confirmé" in result.message


def test_a_domain_held_at_another_registrar_does_not_fail_the_deployment():
    svc = StubService("external")
    assert svc.register_domain(
        "mgplombier.fr", purchase_confirmed=False, log=svc.log,
    ).success is True


def test_a_confirmed_purchase_of_an_unavailable_domain_still_fails():
    svc = StubService("external")
    result = svc.register_domain(
        "mgplombier.fr", purchase_confirmed=True, log=svc.log,
    )
    assert result.success is False
    assert "Impossible d'acheter" in result.message
