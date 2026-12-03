"""Synchronize payment groups between bot DB and 3x-ui client groups."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.logger import log
from database.repositories import PaymentGroupRepository, UserRepository
from services.xui_client import XUIClient, XUIClientError


@dataclass
class SyncReport:
    created_groups: int = 0
    updated_groups: int = 0
    imported_members: int = 0
    removed_members: int = 0
    unmatched_emails: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class GroupSyncService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.group_repo = PaymentGroupRepository(session)
        self.user_repo = UserRepository(session)

    async def _ensure_local_group(self, name: str) -> tuple[object, bool]:
        local = await self.group_repo.get_by_name(name)
        if local:
            return local, False
        try:
            async with self.session.begin_nested():
                local = await self.group_repo.create(name, xui_group_name=name, commit=False)
                await self.session.flush()
            return local, True
        except IntegrityError:
            # Concurrent/partial create or case-index collision: reuse existing row.
            await self.session.rollback()
            local = await self.group_repo.get_by_name(name)
            if local:
                return local, False
            raise

    async def sync_from_xui(self, xui: Optional[XUIClient] = None) -> SyncReport:
        report = SyncReport()
        owns = xui is None
        client = xui or XUIClient()
        if owns:
            await client.__aenter__()
        try:
            xui_groups = await client.list_client_groups()
            all_clients = await client.get_all_clients()
            client_by_email = {
                str(c.get("email") or "").strip().lower(): c
                for c in all_clients
                if c.get("email")
            }
            local_groups = {g.name.lower(): g for g in await self.group_repo.get_all(include_deleted=True)}
            seen_names: set[str] = set()

            for xg in xui_groups:
                name = str(xg.get("name") or "").strip()
                if not name:
                    continue
                key = name.lower()
                if key in seen_names:
                    continue
                seen_names.add(key)
                try:
                    try:
                        emails = await client.get_client_group_emails(name)
                    except Exception as e:
                        report.errors.append(f"{name}: emails: {e}")
                        continue

                    local, created = await self._ensure_local_group(name)
                    if created:
                        report.created_groups += 1
                        local_groups[key] = local

                    # Respect local deletion: keep users ungrouped, do not resurrect.
                    if local.sync_status == "deleted" or (not local.is_active and local.sync_status in {"deleted", "xui_missing"}):
                        remote_members = [str(e).strip() for e in emails if str(e).strip()]
                        if remote_members:
                            try:
                                await client.bulk_remove_clients_from_group(remote_members)
                            except Exception as e:
                                log.warning(f"Could not detach remote members from deleted group '{name}': {e}")
                        await self.group_repo.clear_members(local.id)
                        await self.group_repo.update(
                            local.id,
                            is_active=False,
                            sync_status="deleted",
                            sync_error="Deleted in bot; kept detached from 3x-ui",
                            last_synced_at=datetime.utcnow(),
                            xui_group_name=name,
                        )
                        continue

                    if local.sync_status not in {"pending_push", "error"} and (local.name != name or local.xui_group_name != name):
                        await self.group_repo.update(
                            local.id,
                            name=name,
                            xui_group_name=name,
                            sync_status="synced",
                            sync_error=None,
                            last_synced_at=datetime.utcnow(),
                            commit=False,
                        )

                    members: list[tuple[int, Optional[int]]] = []
                    for email in emails:
                        email_norm = str(email).strip().lower()
                        xclient = client_by_email.get(email_norm)
                        panel_id = xclient.get("id") if xclient else None
                        user = None
                        if panel_id is not None:
                            try:
                                user = await self.user_repo.get_by_panel_client_id(int(panel_id))
                            except Exception:
                                user = None
                        if not user:
                            user = await self.user_repo.get_by_email(str(email).strip())
                        if not user:
                            report.unmatched_emails.append(f"{name}:{email}")
                            continue
                        members.append((user.id, int(panel_id) if panel_id is not None else user.panel_client_id))

                    before = await self.group_repo.list_members(local.id)
                    before_ids = {u.id for _, u in before}
                    after_ids = {uid for uid, _ in members}
                    if before_ids != after_ids and local.sync_status in {"synced", "pending_push", "xui_missing"}:
                        await self.group_repo.set_members(local.id, members, commit=False)
                        report.imported_members += len(after_ids - before_ids)
                        report.removed_members += len(before_ids - after_ids)
                        report.updated_groups += 1

                    await self.group_repo.update(
                        local.id,
                        name=name,
                        xui_group_name=name,
                        sync_status="synced",
                        sync_error=None,
                        last_synced_at=datetime.utcnow(),
                        commit=False,
                    )
                    await self.session.commit()
                except Exception as e:
                    log.error(f"Group sync failed for '{name}': {e}")
                    try:
                        await self.session.rollback()
                    except Exception:
                        pass
                    report.errors.append(f"{name}: {e}")

            for key, local in local_groups.items():
                if key in seen_names:
                    continue
                try:
                    if local.sync_status == "deleted":
                        await self.group_repo.clear_members(local.id)
                        continue
                    has_payments = await self.group_repo.has_payments(local.id)
                    if has_payments:
                        await self.group_repo.clear_members(local.id)
                        await self.group_repo.update(
                            local.id,
                            is_active=False,
                            sync_status="xui_missing",
                            sync_error="Group missing in 3x-ui; kept because payments exist",
                            last_synced_at=datetime.utcnow(),
                        )
                    elif local.sync_status in {"synced", "pending_push", "error"}:
                        await self.group_repo.clear_members(local.id)
                        await self.group_repo.update(
                            local.id,
                            is_active=False,
                            sync_status="xui_missing",
                            sync_error="Group missing in 3x-ui",
                            last_synced_at=datetime.utcnow(),
                        )
                except Exception as e:
                    log.error(f"Group missing-status update failed for '{local.name}': {e}")
                    try:
                        await self.session.rollback()
                    except Exception:
                        pass
                    report.errors.append(f"{local.name}: {e}")
        finally:
            if owns:
                await client.__aexit__(None, None, None)
        return report

    async def push_group(self, group_id: int, xui: Optional[XUIClient] = None) -> None:
        group = await self.group_repo.get_by_id(group_id)
        if not group:
            raise XUIClientError("Group not found")
        owns = xui is None
        client = xui or XUIClient()
        if owns:
            await client.__aenter__()
        try:
            groups = await client.list_client_groups()
            names = {str(g.get("name") or "").strip().lower() for g in groups}
            old_name = group.xui_group_name or group.name
            if old_name.lower() in names and old_name != group.name:
                await client.rename_client_group(old_name, group.name)
            elif group.name.lower() not in names:
                await client.create_client_group(group.name)

            members = await self.group_repo.list_members(group.id)
            emails = [u.email for _, u in members if u.email]
            # Reconcile by diff. Do not swallow errors: a failed read would make
            # to_remove empty and silently skip actual removals in 3x-ui.
            remote_emails = set(await client.get_client_group_emails(group.name))
            to_add = [e for e in emails if e not in remote_emails]
            to_remove = [e for e in remote_emails if e not in set(emails)]
            if to_add:
                await client.bulk_add_clients_to_group(to_add, group.name)
            if to_remove:
                await self._detach_emails_from_group(client, group.name, to_remove)

            await self.group_repo.update(
                group.id,
                xui_group_name=group.name,
                sync_status="synced",
                sync_error=None,
                last_synced_at=datetime.utcnow(),
            )
        except Exception as e:
            await self.group_repo.update(
                group.id, sync_status="error", sync_error=str(e)[:500]
            )
            raise
        finally:
            if owns:
                await client.__aexit__(None, None, None)

    async def _detach_emails_from_group(self, client: XUIClient, group_name: str, emails: list[str]) -> None:
        """Remove emails from 3x-ui group and force-clear client.group.

        Some 3x-ui multi-node setups restore group membership after bulkRemove.
        Clearing client.group and doing a short second pass makes removal sticky.
        """
        unique = [str(e).strip() for e in emails if str(e).strip()]
        if not unique:
            return

        async def _once() -> None:
            await client.bulk_remove_clients_from_group(unique)
            for email in unique:
                try:
                    await client.update_client(email, {"group": ""})
                except Exception as e:
                    log.warning(f"Could not clear client.group for {email} in '{group_name}': {e}")

        await _once()
        await asyncio.sleep(1.5)
        try:
            still = set(await client.get_client_group_emails(group_name))
        except Exception as e:
            log.warning(f"Could not verify detach for '{group_name}': {e}")
            still = set()
        remaining = [e for e in unique if e in still]
        if remaining:
            log.warning(f"Group '{group_name}' restored {len(remaining)} members in 3x-ui; retrying detach")
            await client.bulk_remove_clients_from_group(remaining)
            for email in remaining:
                try:
                    await client.update_client(email, {"group": ""})
                except Exception as e:
                    log.warning(f"Could not clear client.group on retry for {email} in '{group_name}': {e}")

    async def delete_group_remote(self, name: str, xui: Optional[XUIClient] = None) -> None:
        """Detach all members from group in 3x-ui. Do not hard-delete group object.

        Some 3x-ui builds recreate/restore empty groups after deletion; detaching is stable.
        """
        owns = xui is None
        client = xui or XUIClient()
        if owns:
            await client.__aenter__()
        try:
            try:
                emails = await client.get_client_group_emails(name)
            except Exception as e:
                log.warning(f"Could not list emails for group '{name}' before detach: {e}")
                emails = []
            if emails:
                await self._detach_emails_from_group(client, name, emails)
        finally:
            if owns:
                await client.__aexit__(None, None, None)
