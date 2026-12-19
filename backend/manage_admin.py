"""Run locally as the server operator, with the server stopped."""
import argparse
from getpass import getpass
from sqlalchemy import func
from Result import SystemBase, system_engine, SystemSessionLocal, User, Resource, hash_password, validate_password_strength

parser = argparse.ArgumentParser(description='Reset an existing staff password or provision an explicit developer account.')
parser.add_argument('email')
parser.add_argument('--create-developer', metavar='NAME', help='Explicitly provision a new developer if the email is unused.')
args = parser.parse_args()
email = args.email.strip().lower()
if '@' not in email: parser.error('Enter a valid email address.')
password = getpass('New password: ')
if password != getpass('Confirm password: '): parser.error('Passwords do not match.')
try: validate_password_strength(password)
except Exception as exc: parser.error(str(exc.detail))
SystemBase.metadata.create_all(system_engine)
with SystemSessionLocal() as db:
    user = db.query(User).filter(func.lower(User.email) == email).first()
    resource = db.query(Resource).filter(func.lower(Resource.email) == email).first()
    if user:
        if not resource: parser.error('Existing account has no resource profile.')
        user.hashed_password = hash_password(password)
    elif args.create_developer:
        if resource: parser.error('Email already has a resource profile; use OTP registration.')
        name = args.create_developer.strip()
        if not name or db.query(User).filter(func.lower(User.username) == name.lower()).first(): parser.error('Invalid or duplicate name.')
        db.add(Resource(name=name, email=email, account_type='Developer'))
        db.add(User(username=name, email=email, role='Developer', hashed_password=hash_password(password)))
    else: parser.error('No account exists. Use --create-developer only for intentional developer provisioning.')
    db.commit()
print('Password saved. Previous sessions for this account are invalid.')
