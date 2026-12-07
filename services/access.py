"""Who may read a dataset.

A dataset has one of three visibilities:

  public    anyone, signed in or not. Listed in the FAIR Data Point and VoID.
  internal  any signed-in member of this instance. On an internal-mode instance
            that is exactly the people the allowlist let register.
  private   its owner only.

Stored as two columns so that every query asking "is this public?" stays
correct without knowing about the third option: `is_public` is 1 only for
public, and `members_only` marks a non-public dataset as internal rather than
private. A non-public row with members_only unset is private, so anything that
reads only `is_public` fails closed.

Every read path goes through can_read() or readable_sql(); keep it that way, so
the rule lives in one place.
"""
from flask_login import current_user

import config

PUBLIC, INTERNAL, PRIVATE = "public", "internal", "private"

LABELS = {
    PUBLIC:   "Public — anyone can query and browse it",
    INTERNAL: "Internal — only signed-in members of this instance",
    PRIVATE:  "Private — only you",
}


def visibility(ds):
    """'public', 'internal' or 'private' for a dataset row."""
    if ds["is_public"]:
        return PUBLIC
    return INTERNAL if _members_only(ds) else PRIVATE


def _members_only(ds):
    try:
        return bool(ds["members_only"])
    except (KeyError, IndexError):
        # A row selected without the column. Treat it as private: the safe side.
        return False


def can_read(ds, user=None):
    """Whether `user` (default: the current user) may see this dataset."""
    user = current_user if user is None else user
    vis = visibility(ds)
    if vis == PUBLIC:
        return True
    if not user.is_authenticated:
        return False
    if vis == INTERNAL:
        return True
    return user.id == ds["user_id"]


def readable_sql(alias="d", user=None):
    """A WHERE fragment and its parameters selecting the datasets `user` may see."""
    user = current_user if user is None else user
    if not user.is_authenticated:
        return f"{alias}.is_public = 1", ()
    return (f"({alias}.is_public = 1 OR {alias}.members_only = 1 "
            f"OR {alias}.user_id = ?)", (user.id,))


def columns_for(choice):
    """(is_public, members_only) for a visibility chosen in a form."""
    if choice == PUBLIC:
        return 1, 0
    if choice == INTERNAL:
        return 0, 1
    return 0, 0


def choices(current=None):
    """The visibilities an owner may pick on this instance.

    Internal is offered only in internal mode, where "signed-in member" means
    someone the host's allowlist admitted. A community instance's members are
    anyone holding an invite, and a local one has a single user, so there it
    would mean something different, or nothing. A dataset already internal keeps
    the option, so editing it elsewhere never silently changes who can see it.
    """
    if config.IS_INTERNAL or current == INTERNAL:
        return [PUBLIC, INTERNAL, PRIVATE]
    return [PUBLIC, PRIVATE]
