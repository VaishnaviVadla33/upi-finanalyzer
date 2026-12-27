"""Groups: create, join, invite, members, roles, and the entries members chose to share."""
import os
import secrets
import time
from datetime import datetime

from flask import jsonify, redirect, render_template, request, session, url_for
from google.cloud.firestore_v1.base_query import FieldFilter

from features.group_expenses import (
    GUEST, group_balances, is_active_member, is_group_admin, is_guest, load_expenses, member_list, member_name, owed_to,
    replace_person, tell_people,
)
from shared.server import (
    app, current_store, db, deliver_email, email_ready, groups_collection, is_demo, load_entries, load_settings,
    login_required, problem, too_many, user_settings_collection, valid_email,
)


@app.route('/group-dashboard')
def group_dashboard():
    return redirect(url_for('group'))


@app.route('/group')
@login_required
def group():
    return render_template('groups.html',
                           user_name=session.get('user_name'),
                           active_page='group')


def find_groups(email):
    """Return this person's groups without reading everyone else's."""
    settings = load_settings(email)
    if settings.get('groups_indexed'):
        return list(groups_collection.where(filter=FieldFilter('member_emails', 'array_contains', email)).get())
    # Groups made before the list of emails existed: look through all of them once per person, and add it
    mine = []
    for doc in groups_collection.stream():
        members = doc.to_dict().get('members') or []
        if any(m.get('email') == email for m in members):
            mine.append(doc)
            if 'member_emails' not in doc.to_dict():
                doc.reference.update({'member_emails': member_list(members)['member_emails']})
    user_settings_collection.document(email).set({'groups_indexed': True}, merge=True)
    return mine


def new_invite_code():
    return ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))  # no 0/O or 1/I


def group_for_page(doc):
    """Return a group with dates as text, so it can be sent to the browser."""
    data = {key: value.isoformat() if isinstance(value, datetime) else value for key, value in doc.to_dict().items()}
    data.pop('member_emails', None)
    data['members'] = [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in m.items()}
                       for m in data.get('members') or []]
    return dict(data, id=doc.id)


@app.route('/api/groups', methods=['GET'])
@login_required
def get_all_groups():
    """Groups this person is in, has put away, or has asked to join."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available'})
    email, groups = session['user_email'], []
    try:
        found = find_groups(email)
        mine_in = [doc.id for doc in found if not doc.to_dict().get('is_archived') and is_active_member(doc.to_dict(), email)]
        owed = {group_id: group_balances(rows).get(email, 0) / 100 for group_id, rows in load_expenses(mine_in).items()}
        for doc in found:
            group = group_for_page(doc)
            short = {key: group.get(key) for key in ('id', 'name', 'type', 'color')} | {'members': []}
            mine = next((m for m in group['members'] if m.get('email') == email), {})
            if group.get('is_archived'):
                if group.get('admin_email') == email:
                    groups.append(dict(short, archived=True))
            elif mine.get('status') == 'pending':
                # Waiting for approval: show that the request exists, but nothing about the group's people
                groups.append(dict(short, waiting=True))
            elif mine:
                groups.append(dict(group, owed=owed.get(group['id'], 0)))
        return jsonify({'success': True, 'groups': groups})
    except Exception as e:
        return problem(e, 'Could not load your groups.')


@app.route('/api/group/<group_id>', methods=['GET'])
@login_required
def get_group_detail(group_id):
    """Get single group details"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        if not is_active_member(group.to_dict(), user_email):
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        return jsonify({'success': True, 'data': group_for_page(group)})
    except Exception as e:
        return problem(e)


@app.route('/api/create-group', methods=['POST'])
@login_required
def create_group():
    """Create a new group with enhanced features"""
    try:
        data = request.get_json(silent=True) or {}
        user_email = session.get('user_email')
        user_name = session.get('user_name', user_email.split('@')[0])
        
        # Generate unique invite code
        invite_code = new_invite_code()
        
        group = {
            # Basic info
            'name': str(data.get('name') or '').strip()[:80] or 'Untitled group',
            'description': data.get('description', ''),
            'type': data.get('type', 'Other'),  # Family, Friends, Roommates, Trip, Project, Other
            
            # Visual customization
            'avatar': data.get('avatar', ''),  # URL or base64
            'color': data.get('color', '#1b2a6b'),  # Hex color
            
            # Settings
            'currency': data.get('currency', 'INR'),
            'privacy': data.get('privacy', 'private'),  # public/private
            'auto_approve': data.get('auto_approve', False),
            
            # Access control
            'invite_code': invite_code,
            'admin_email': user_email,
            
            # Members
            'members': [{
                'email': user_email,
                'name': user_name,
                'role': 'admin',  # admin, member, viewer
                'status': 'active',
                'joined_at': datetime.now(),
                'total_spending': 0,
                'transaction_count': 0
            }],
            
            # Stats
            'created_at': datetime.now(),
            'updated_at': datetime.now(),
            'total_transactions': 0,
            'total_spending': 0,
            'is_archived': False,
            
            # Notifications
            'notification_settings': {
                'new_expense': True,
                'payment_received': True,
                'member_joined': True,
                'budget_alert': True
            }
        }
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        group['member_emails'] = [user_email]
        group['id'] = groups_collection.add(group)[1].id
            
        return jsonify({'success': True, 'group': group, 'message': 'Group created.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/settings', methods=['PUT'])
@login_required
def update_group_settings(group_id):
    """Update group settings (3.1-3.8)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get group
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        is_admin = is_group_admin(group_data, user_email)
        
        if not is_admin:
            return jsonify({'success': False, 'message': 'Only admins can update group settings'})
        
        # Update fields
        updates = {'updated_at': datetime.now()}
        
        if 'name' in data:
            updates['name'] = str(data['name'] or '').strip()[:80] or 'Untitled group'
        if 'description' in data:
            updates['description'] = data['description']
        if 'avatar' in data:
            updates['avatar'] = data['avatar']
        if 'color' in data:
            updates['color'] = data['color']
        if 'type' in data:
            updates['type'] = data['type']
        if 'currency' in data:
            updates['currency'] = data['currency']
        if 'privacy' in data:
            updates['privacy'] = data['privacy']
        if 'auto_approve' in data:
            updates['auto_approve'] = data['auto_approve']
        if 'notification_settings' in data:
            updates['notification_settings'] = data['notification_settings']
        
        # Regenerate invite code if requested
        if data.get('regenerate_invite_code'):
            updates['invite_code'] = new_invite_code()
        
        group_ref.update(updates)
        
        return jsonify({'success': True, 'message': 'Group settings updated', 'updates': updates})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/archive', methods=['POST'])
@login_required
def archive_group(group_id):
    """Archive/unarchive group (3.6)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check admin
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only admin can archive group'})
        
        is_archived = data.get('archive', True)
        group_ref.update({
            'is_archived': is_archived,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Group put away.' if is_archived else 'Group is back.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/delete', methods=['DELETE'])
@login_required
def delete_group(group_id):
    """Delete group permanently (3.5)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Only admin can delete
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only admin can delete group'})
        
        for expense in load_expenses([group_id])[group_id]:
            current_store().collection('group_expenses').document(expense['id']).delete()
        group_ref.delete()
        
        return jsonify({'success': True, 'message': 'Group deleted successfully'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/members', methods=['GET'])
@login_required
def get_group_members(group_id):
    """Get all group members with details (2.4, 2.9, 2.10)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        members = group_data.get('members', [])
        
        # Format member data
        formatted_members = []
        for member in members:
            formatted_members.append({
                'email': member.get('email'),
                'name': member.get('name'),
                'role': member.get('role', 'member'),
                'status': member.get('status', 'active'),
                'joined_at': member.get('joined_at').isoformat() if isinstance(member.get('joined_at'), datetime) else member.get('joined_at'),
                'total_spending': member.get('total_spending', 0),
                'transaction_count': member.get('transaction_count', 0)
            })
        
        return jsonify({'success': True, 'members': formatted_members})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/member/<member_email>', methods=['DELETE'])
@login_required
def remove_member(group_id, member_email):
    """Remove member from group (2.6)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        is_admin = is_group_admin(group_data, user_email)
        
        if not is_admin:
            return jsonify({'success': False, 'message': 'Only admins can remove members'})
        
        # Cannot remove admin
        if member_email == group_data.get('admin_email'):
            return jsonify({'success': False, 'message': 'Cannot remove group owner'})
        
        if not any(m.get('email') == member_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'Member not found'})
        if not is_active_member(group_data, member_email):
            waiting = [m for m in group_data['members'] if m.get('email') != member_email]
            group_ref.update({**member_list(waiting), 'updated_at': datetime.now()})
            return jsonify({'success': True, 'message': 'Request declined.'})
        if owed_to(member_email, group_id):
            return jsonify({'success': False, 'message': 'They still owe money or are owed some. Settle it under Balances first.'})
        group_ref.update(without_member(group_data, member_email))
        return jsonify({'success': True, 'message': 'Removed from the group.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/member/<member_email>/approve', methods=['POST'])
@login_required
def approve_member(group_id, member_email):
    if not db:
        return jsonify({'success': False, 'message': 'Database not available'})
    group_ref = groups_collection.document(group_id)
    group = group_ref.get()
    if not group.exists:
        return jsonify({'success': False, 'message': 'Group not found'})
    group_data = group.to_dict()
    if not is_group_admin(group_data, session['user_email']):
        return jsonify({'success': False, 'message': 'Only admins can approve people'})
    member = next((m for m in group_data.get('members', []) if m.get('email') == member_email), None)
    if not member:
        return jsonify({'success': False, 'message': 'Member not found'})
    member['status'] = 'active'
    group_ref.update({'members': group_data['members'], 'updated_at': datetime.now()})
    tell_people([member_email], f'joined:{group_id}', f"You are in {group_data.get('name')}", 'You can now add and split expenses.')
    return jsonify({'success': True, 'message': f"{member.get('name') or member_email} can now see the group."})


@app.route('/api/group/<group_id>/member/role', methods=['PUT'])
@login_required
def update_member_role(group_id):
    """Assign member roles (2.5)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        member_email = data.get('member_email')
        new_role = data.get('role')  # admin, member, viewer
        
        if not member_email or not new_role:
            return jsonify({'success': False, 'message': 'Member email and role required'})
        
        if new_role not in ['admin', 'member', 'viewer'] or is_guest(member_email):
            return jsonify({'success': False, 'message': 'Invalid role'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only group owner can change roles'})
        
        # Update member role
        members = group_data.get('members', [])
        updated = False
        for member in members:
            if member.get('email') == member_email:
                member['role'] = new_role
                updated = True
                break
        
        if not updated:
            return jsonify({'success': False, 'message': 'Member not found'})
        
        group_ref.update({
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': f"Member role updated to {new_role}"})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/transfer-ownership', methods=['POST'])
@login_required
def transfer_ownership(group_id):
    """Transfer group ownership (2.8)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        new_admin_email = data.get('new_admin_email')
        
        if not new_admin_email:
            return jsonify({'success': False, 'message': 'New admin email required'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Only current admin can transfer
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only current admin can transfer ownership'})
        
        # Check if new admin is a member
        members = group_data.get('members', [])
        new_admin_exists = False
        for member in members:
            if member.get('email') == new_admin_email and member.get('status') != 'pending' and not is_guest(new_admin_email):
                new_admin_exists = True
                member['role'] = 'admin'
            elif member.get('email') == user_email:
                member['role'] = 'member'
        
        if not new_admin_exists:
            return jsonify({'success': False, 'message': 'Choose someone who has already joined'})
        
        group_ref.update({
            'admin_email': new_admin_email,
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Ownership transferred successfully'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/invite-link', methods=['GET'])
@login_required
def get_invite_link(group_id):
    """Generate shareable invite link (2.3)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        invite_code = group_data.get('invite_code')
        
        return jsonify({
            'success': True,
            'invite_code': invite_code,
            'group_name': group_data.get('name')
        })
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/invite-email', methods=['POST'])
@login_required
def invite_by_email(group_id):
    """Invite member via email"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        invite_email = str(data.get('email') or '').strip().lower()
        
        if not valid_email(invite_email):
            return jsonify({'success': False, 'message': 'Enter a valid email address.'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        # Check if email already a member
        if any(m.get('email') == invite_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'User is already a member'})
        
        invite_code = group_data.get('invite_code')
        group_name = group_data.get('name')
        inviter_name = session.get('user_name', user_email)
        
        if is_demo():
            return jsonify({'success': False, 'message': f'The demo does not send email. The code to share is {invite_code}.'})

        if not email_ready():
            return jsonify({'success': False, 'message': f'Email is not set up here yet. Share this code instead: {invite_code}'})
        if too_many('invite', user_email, 20, 60 * 24):
            return jsonify({'success': False, 'message': f'You have sent many invites today. Share this code instead: {invite_code}'})
        # Names are typed by people, so keep them on one line: a subject cannot hold a line break
        subject = ' '.join(f'Join "{group_name}" on FinAnalyzer'.split())
        sent = deliver_email(invite_email, subject, f"""Hi!

{inviter_name} invited you to join "{group_name}" on FinAnalyzer.

Your invite code: {invite_code}

On the Groups page, choose "Join with a code" and enter it.""")
        if not sent:
            return jsonify({'success': False, 'message': f'The email could not be sent. Share this code instead: {invite_code}'})
        return jsonify({'success': True, 'message': f'Invite sent to {invite_email}'})
    except Exception as e:
        return problem(e)


@app.route('/api/join-group', methods=['POST'])
@login_required
def join_group():
    """Join group via invite code with auto-approve support"""
    try:
        data = request.get_json(silent=True) or {}
        invite_code = str(data.get('invite_code') or '').strip().upper()
        user_email = session.get('user_email')
        user_name = session.get('user_name', user_email.split('@')[0])
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        
        if too_many('join', user_email, 10, 15):
            return jsonify({'success': False, 'message': 'Too many attempts. Please wait a few minutes.'})
        groups = groups_collection.where(filter=FieldFilter('invite_code', '==', invite_code)).get()
        if not groups:
            return jsonify({'success': False, 'message': 'No group has that code. Check it and try again.'})
        
        group_doc = groups[0]
        group_data = group_doc.to_dict()
        
        # Check if already a member
        if any(m['email'] == user_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'You are already a member of this group.'})
        
        # Check auto-approve setting
        auto_approve = group_data.get('auto_approve', False)
        
        new_member = {
            'email': user_email,
            'name': user_name,
            'role': 'member',
            'status': 'active' if auto_approve else 'pending',
            'joined_at': datetime.now(),
            'total_spending': 0,
            'transaction_count': 0
        }
        
        group_data['members'].append(new_member)
        group_doc.reference.update({
            **member_list(group_data['members']),
            'updated_at': datetime.now()
        })
        
        admins = [m.get('email') for m in group_data['members'] if is_group_admin(group_data, m.get('email'))]
        tell_people(admins, f'join:{group_doc.id}:{user_email}:{time.time():.0f}',
                    f"{group_data.get('name')}: {user_name} {'joined' if auto_approve else 'wants to join'}",
                    'Open the group to see everyone.' if auto_approve else 'Open the group and approve them under People.')
        message = 'You joined the group.' if auto_approve else 'Request sent. A group admin has to approve it.'
        
        return jsonify({
            'success': True,
            'message': message,
            'status': 'active' if auto_approve else 'pending'
        })
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/leave', methods=['POST'])
@login_required
def leave_group(group_id):
    """Leave group (2.7)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Admin cannot leave - must transfer ownership first
        if group_data.get('admin_email') == user_email:
            return jsonify({'success': False, 'message': 'Make someone else the owner first, or delete the group.'})
        
        # Someone still waiting for approval has no expenses, so they can always go
        if owed_to(user_email, group_id):
            return jsonify({'success': False, 'message': 'You still owe money or are owed some. Settle it under Balances first.'})
        group_ref.update(without_member(group_data, user_email))

        return jsonify({'success': True, 'message': 'Left group successfully.'})
    except Exception as e:
        return problem(e)


def without_member(group, email):
    """What to save when someone leaves. Their name is kept, so older expenses still make sense."""
    gone = [m for m in group.get('past_members') or [] if m.get('email') != email]
    return {**member_list([m for m in group.get('members') or [] if m.get('email') != email]),
            'past_members': [*gone, {'email': email, 'name': member_name(group, email)}], 'updated_at': datetime.now()}


def remove_from_groups(email):
    """The account is being removed. The person becomes a guest with only a name, so nobody else's balance changes."""
    for doc in groups_collection.stream():
        group = doc.to_dict()
        members, past = group.get('members') or [], group.get('past_members') or []
        if not any(m.get('email') == email for m in [*members, *past]) and group.get('admin_email') != email:
            continue
        others = [m for m in members if m.get('email') != email and m.get('status') != 'pending' and not is_guest(m.get('email'))]
        expenses = load_expenses([doc.id])[doc.id]
        if not others:  # only this person used it
            for expense in expenses:
                current_store().collection('group_expenses').document(expense['id']).delete()
            doc.reference.delete()
            continue
        guest, me = GUEST + secrets.token_hex(6), next((m for m in members if m.get('email') == email), None)
        for expense in expenses:
            people = [expense['paid_by'], expense.get('added_by'), *[s['email'] for s in expense.get('split') or []]]
            if email in people:
                changed = replace_person(expense, email, guest)
                current_store().collection('group_expenses').document(expense['id']).update({
                    'paid_by': changed['paid_by'], 'split': changed['split'], 'split_by': changed.get('split_by'),
                    'added_by': guest if expense.get('added_by') == email else expense.get('added_by')})
        changes = {'past_members': [{**m, 'email': guest} if m.get('email') == email else m for m in past], 'updated_at': datetime.now()}
        if group.get('admin_email') == email:
            owner = next((m for m in others if m.get('role') == 'admin'), others[0])
            owner['role'] = 'admin'
            changes['admin_email'] = owner['email']
        stays = [m for m in members if m.get('email') != email]
        if me and me.get('status') != 'pending':
            stays.append({'email': guest, 'name': member_name(group, email), 'role': 'guest', 'status': 'active', 'joined_at': datetime.now()})
        # Last, so a failure above leaves the person here to try again
        doc.reference.update({**member_list(stays), **changes})


@app.route('/join/<code>')
def join_link(code):
    """An invite link. It only fills in the code: the person still presses Join."""
    code = ''.join(c for c in code.upper() if c.isascii() and c.isalnum())[:8]
    if 'user_email' in session and not is_demo():
        return redirect(url_for('group', join=code))
    response = redirect(url_for('auth_page'))
    response.set_cookie('join', code, max_age=24 * 3600, httponly=True, samesite='Lax', secure=bool(os.getenv('RENDER')))
    return response


# GROUP ANALYTICS & REPORTS APIs
GROUP_FIELDS = ('id', 'name', 'amount', 'payment_type', 'payee_type', 'date', 'time', 'submitted_by')


@app.route('/api/group-analytics/<group_id>', methods=['GET'])
@login_required
def group_analytics_detail(group_id):
    """All entries of the members who chose to share them with this group"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get group
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        if not is_active_member(group_data, user_email):
            return jsonify({'success': False, 'message': 'Not a member of this group'})
        
        emails = [m.get('email') for m in group_data.get('members', []) if m.get('status') != 'pending' and m.get('shares_entries') is True]
        entries = [dict(t, submitted_by=email) for email, rows in load_entries(emails).items() for t in rows]
        # Only what the page shows: a UTR identifies a bank transfer, so members do not get each other's
        return jsonify({'success': True, 'transactions': [{key: t[key] for key in GROUP_FIELDS} for t in entries]})
    except Exception as e:
        return problem(e, 'Could not load this group.')
