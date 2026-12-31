# Run by `zulip-release invite` with `manage.py shell`: what the page "Invite users" does, but it prints the link instead
# of sending it. The link is for one address, works once and for ten days.
import os

from django.conf import settings

from confirmation.models import Confirmation, create_confirmation_link
from zerver.models import PreregistrationUser, Realm, UserProfile

email = os.environ["ZULIP_INVITE"]
realm = Realm.objects.get(string_id="")
if UserProfile.objects.filter(realm=realm, delivery_email__iexact=email).exists():
    raise SystemExit("there is an account with this address already")
owner = UserProfile.objects.filter(realm=realm, role=UserProfile.ROLE_REALM_OWNER, is_active=True).order_by("id").first()
invited = PreregistrationUser.objects.create(
    email=email,
    realm=realm,
    referred_by=owner,
    invited_as=PreregistrationUser.INVITE_AS["MEMBER"],
    include_realm_default_subscriptions=True,
)
print(
    create_confirmation_link(
        invited, Confirmation.INVITATION, validity_in_minutes=settings.INVITATION_LINK_VALIDITY_DAYS * 24 * 60
    )
)
