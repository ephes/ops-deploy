# Run by the deploy with `manage.py shell`: the one organisation, and its first owner. An organisation that exists
# keeps its settings; only its name follows the deploy. The start password comes from zulip-secrets.conf.
import json
import os

from zerver.actions.create_realm import do_create_realm
from zerver.actions.create_user import do_create_user
from zerver.actions.realm_settings import do_set_realm_property
from zerver.models import Realm, UserProfile
from zproject.config import get_secret

want = json.loads(os.environ["ZULIP_BOOTSTRAP"])
realm = Realm.objects.filter(string_id="").first()
if realm is None:
    password = get_secret("bootstrap_admin_password")
    assert password
    realm = do_create_realm(
        string_id="",
        name=want["name"],
        invite_required=True,
        emails_restricted_to_domains=False,
        default_language=want["language"],
        enable_spectator_access=False,
        org_type=Realm.ORG_TYPES["business"]["id"],
    )
    do_set_realm_property(realm, "require_e2ee_push_notifications", True, acting_user=None)
elif realm.name != want["name"]:
    do_set_realm_property(realm, "name", want["name"], acting_user=None)
if not UserProfile.objects.filter(realm=realm, is_bot=False).exists():
    owner = do_create_user(
        want["admin_email"],
        get_secret("bootstrap_admin_password"),
        realm,
        want["admin_name"],
        role=UserProfile.ROLE_REALM_OWNER,
        realm_creation=True,
        tos_version=UserProfile.TOS_VERSION_BEFORE_FIRST_LOGIN,
        default_language=want["language"],
        acting_user=None,
    )
print("organisation ready")
