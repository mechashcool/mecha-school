"""Add opt-in mobile sessions and account invalidation metadata."""
from alembic import op
import sqlalchemy as sa


revision = 'ms1a9c24f365'
down_revision = 'x5y7z9a1b3c4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('mobile_auth_invalidated_at', sa.DateTime(timezone=True)))
    op.add_column('mobile_device_tokens', sa.Column('owner_session_id', sa.Uuid()))
    op.add_column('mobile_device_tokens', sa.Column('owner_session_created_at', sa.DateTime(timezone=True)))
    op.create_table(
        'mobile_auth_sessions',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('account_stamp', sa.DateTime(timezone=True)),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('refresh_digest', sa.LargeBinary(32), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_refresh_at', sa.DateTime(timezone=True)),
        sa.Column('idle_expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('absolute_expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.Column('recovery_source_digest', sa.LargeBinary(32)),
        sa.Column('recovery_operation_digest', sa.LargeBinary(32)),
        sa.Column('recovery_expires_at', sa.DateTime(timezone=True)),
        sa.Column('recovery_key_id', sa.String(32)),
        sa.Column('recovery_ciphertext', sa.LargeBinary()),
        sa.Column('legacy_digest', sa.LargeBinary(32), unique=True),
        sa.Column('legacy_expires_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint('generation > 0', name='ck_mobile_auth_generation'),
        sa.CheckConstraint(
            'created_at < idle_expires_at AND idle_expires_at <= absolute_expires_at',
            name='ck_mobile_auth_deadlines',
        ),
        sa.CheckConstraint(
            '(legacy_digest IS NULL) = (legacy_expires_at IS NULL)',
            name='ck_mobile_auth_legacy_pair',
        ),
    )
    op.create_index('ix_mobile_auth_sessions_user_id', 'mobile_auth_sessions', ['user_id'])
    op.create_index('ix_mobile_auth_sessions_idle_expires_at', 'mobile_auth_sessions', ['idle_expires_at'])
    op.execute("""
        CREATE FUNCTION stamp_mobile_account_invalidation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.password_hash IS DISTINCT FROM OLD.password_hash
               OR (OLD.is_active IS TRUE AND NEW.is_active IS NOT TRUE) THEN
                NEW.mobile_auth_invalidated_at := GREATEST(
                    clock_timestamp(),
                    OLD.mobile_auth_invalidated_at + interval '1 microsecond'
                );
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER stamp_mobile_account_invalidation
        BEFORE UPDATE OF password_hash, is_active ON users
        FOR EACH ROW EXECUTE FUNCTION stamp_mobile_account_invalidation()
    """)


def downgrade():
    op.execute('DROP TRIGGER stamp_mobile_account_invalidation ON users')
    op.execute('DROP FUNCTION stamp_mobile_account_invalidation()')
    op.drop_table('mobile_auth_sessions')
    op.drop_column('mobile_device_tokens', 'owner_session_created_at')
    op.drop_column('mobile_device_tokens', 'owner_session_id')
    op.drop_column('users', 'mobile_auth_invalidated_at')
