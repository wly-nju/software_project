-- Generated for review; install with schema-init.
CREATE TABLE identities (
	identity_key VARCHAR(64) NOT NULL, 
	display_name VARCHAR(128) NOT NULL, 
	encrypted_id BLOB NOT NULL, 
	encrypted_phone BLOB NOT NULL, 
	CONSTRAINT pk_identities PRIMARY KEY (identity_key)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE schema_revisions (
	revision INTEGER NOT NULL AUTO_INCREMENT, 
	signature VARCHAR(64) NOT NULL, 
	installed_at DATETIME(6) NOT NULL, 
	CONSTRAINT pk_schema_revisions PRIMARY KEY (revision)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE security_bindings (
	name VARCHAR(32) NOT NULL, 
	fingerprint VARCHAR(64) NOT NULL, 
	installed_at DATETIME(6) NOT NULL, 
	CONSTRAINT pk_security_bindings PRIMARY KEY (name)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE users (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	username VARCHAR(191) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	account_kind VARCHAR(13) NOT NULL, 
	CONSTRAINT pk_users PRIMARY KEY (id), 
	CONSTRAINT uq_users_kind UNIQUE (id, account_kind), 
	CONSTRAINT uq_users_username UNIQUE (username), 
	CONSTRAINT ck_users_account_kind CHECK (account_kind IN ('ordinary', 'administrator'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE audit_logs (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	actor_user_id VARCHAR(36), 
	actor_role VARCHAR(32) NOT NULL, 
	action VARCHAR(128) NOT NULL, 
	object_type VARCHAR(64) NOT NULL, 
	object_id VARCHAR(36) NOT NULL, 
	before_after JSON NOT NULL, 
	result VARCHAR(32) NOT NULL, 
	reason TEXT, 
	CONSTRAINT pk_audit_logs PRIMARY KEY (id), 
	CONSTRAINT fk_audit_logs_actor_user_id_users FOREIGN KEY(actor_user_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_audit_logs_object_id ON audit_logs (object_id);

CREATE TABLE events (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	owner_user_id VARCHAR(36) NOT NULL, 
	name TEXT NOT NULL, 
	category VARCHAR(128) NOT NULL, 
	description TEXT NOT NULL, 
	status VARCHAR(9) NOT NULL, 
	publish_at DATETIME(6), 
	CONSTRAINT pk_events PRIMARY KEY (id), 
	CONSTRAINT fk_events_owner_user_id_users FOREIGN KEY(owner_user_id) REFERENCES users (id), 
	CONSTRAINT ck_events_status CHECK (status IN ('draft', 'reviewing', 'rejected', 'approved', 'published', 'withdrawn'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE notifications (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	recipient_user_id VARCHAR(36) NOT NULL, 
	object_id VARCHAR(36) NOT NULL, 
	subject VARCHAR(191) NOT NULL, 
	body TEXT NOT NULL, 
	is_read BOOL NOT NULL, 
	CONSTRAINT pk_notifications PRIMARY KEY (id), 
	CONSTRAINT fk_notifications_recipient_user_id_users FOREIGN KEY(recipient_user_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_notifications_recipient_user_id ON notifications (recipient_user_id);

CREATE TABLE user_profiles (
	user_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	verified_at DATETIME(6) NOT NULL, 
	nickname VARCHAR(128) NOT NULL, 
	CONSTRAINT pk_user_profiles PRIMARY KEY (user_id), 
	CONSTRAINT fk_user_profiles_user_id_users FOREIGN KEY(user_id) REFERENCES users (id), 
	CONSTRAINT fk_user_profiles_identity_key_identities FOREIGN KEY(identity_key) REFERENCES identities (identity_key)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE user_spectators (
	user_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	CONSTRAINT pk_user_spectators PRIMARY KEY (user_id, identity_key), 
	CONSTRAINT fk_user_spectators_user_id_users FOREIGN KEY(user_id) REFERENCES users (id), 
	CONSTRAINT fk_user_spectators_identity_key_identities FOREIGN KEY(identity_key) REFERENCES identities (identity_key)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE change_requests (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	event_id VARCHAR(36) NOT NULL, 
	applicant_id VARCHAR(36) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	payload JSON NOT NULL, 
	previous_sales JSON NOT NULL, 
	reason TEXT NOT NULL, 
	review_reason TEXT, 
	reviewer_id VARCHAR(36), 
	active_event VARCHAR(36) GENERATED ALWAYS AS (CASE WHEN state IN ('pending','rejected') THEN event_id ELSE NULL END) STORED, 
	CONSTRAINT pk_change_requests PRIMARY KEY (id), 
	CONSTRAINT uq_change_active UNIQUE (active_event), 
	CONSTRAINT fk_change_requests_event_id_events FOREIGN KEY(event_id) REFERENCES events (id), 
	CONSTRAINT fk_change_requests_applicant_id_users FOREIGN KEY(applicant_id) REFERENCES users (id), 
	CONSTRAINT fk_change_requests_reviewer_id_users FOREIGN KEY(reviewer_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_change_requests_event_id ON change_requests (event_id);

CREATE TABLE event_details (
	event_id VARCHAR(36) NOT NULL, 
	content JSON NOT NULL, 
	CONSTRAINT pk_event_details PRIMARY KEY (event_id), 
	CONSTRAINT fk_event_details_event_id_events FOREIGN KEY(event_id) REFERENCES events (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE event_media (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	event_id VARCHAR(36) NOT NULL, 
	label VARCHAR(128) NOT NULL, 
	mime_type VARCHAR(64) NOT NULL, 
	content BLOB(16000000) NOT NULL, 
	CONSTRAINT pk_event_media PRIMARY KEY (id), 
	CONSTRAINT fk_event_media_event_id_events FOREIGN KEY(event_id) REFERENCES events (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE notification_deliveries (
	notification_id VARCHAR(36) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	attempts INTEGER NOT NULL, 
	next_attempt_at DATETIME(6) NOT NULL, 
	simulated_failure BOOL NOT NULL, 
	CONSTRAINT pk_notification_deliveries PRIMARY KEY (notification_id), 
	CONSTRAINT fk_notification_deliveries_notification_id_notifications FOREIGN KEY(notification_id) REFERENCES notifications (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE reminder_subscriptions (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	event_id VARCHAR(36) NOT NULL, 
	active BOOL NOT NULL, 
	notified_at DATETIME(6), 
	CONSTRAINT pk_reminder_subscriptions PRIMARY KEY (id), 
	CONSTRAINT uq_reminder_user_event UNIQUE (user_id, event_id), 
	CONSTRAINT fk_reminder_subscriptions_user_id_users FOREIGN KEY(user_id) REFERENCES users (id), 
	CONSTRAINT fk_reminder_subscriptions_event_id_events FOREIGN KEY(event_id) REFERENCES events (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE sessions (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	event_id VARCHAR(36) NOT NULL, 
	city VARCHAR(128) NOT NULL, 
	venue TEXT NOT NULL, 
	starts_at DATETIME(6) NOT NULL, 
	ends_at DATETIME(6) NOT NULL, 
	sales_opens_at DATETIME(6) NOT NULL, 
	sales_closes_at DATETIME(6) NOT NULL, 
	capacity INTEGER NOT NULL, 
	sales_status VARCHAR(9) NOT NULL, 
	waitlist_enabled BOOL NOT NULL, 
	transfer_enabled BOOL NOT NULL, 
	CONSTRAINT pk_sessions PRIMARY KEY (id), 
	CONSTRAINT ck_sessions_capacity CHECK (capacity >= 0), 
	CONSTRAINT ck_sessions_times CHECK (starts_at < ends_at), 
	CONSTRAINT ck_sessions_sales_times CHECK (sales_opens_at < sales_closes_at), 
	CONSTRAINT fk_sessions_event_id_events FOREIGN KEY(event_id) REFERENCES events (id), 
	CONSTRAINT ck_sessions_sales_status CHECK (sales_status IN ('scheduled', 'open', 'paused', 'cancelled', 'ended'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_sessions_event_id ON sessions (event_id);

CREATE TABLE cancellation_requests (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	event_id VARCHAR(36) NOT NULL, 
	session_id VARCHAR(36), 
	applicant_id VARCHAR(36) NOT NULL, 
	cause VARCHAR(32) NOT NULL, 
	reason TEXT NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	review_reason TEXT, 
	CONSTRAINT pk_cancellation_requests PRIMARY KEY (id), 
	CONSTRAINT fk_cancellation_requests_event_id_events FOREIGN KEY(event_id) REFERENCES events (id), 
	CONSTRAINT fk_cancellation_requests_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id), 
	CONSTRAINT fk_cancellation_requests_applicant_id_users FOREIGN KEY(applicant_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE offline_bundles (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	checker_id VARCHAR(36) NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	expires_at DATETIME(6) NOT NULL, 
	payload_digest VARCHAR(64) NOT NULL, 
	CONSTRAINT pk_offline_bundles PRIMARY KEY (id), 
	CONSTRAINT fk_offline_bundles_checker_id_users FOREIGN KEY(checker_id) REFERENCES users (id), 
	CONSTRAINT fk_offline_bundles_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE orders (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	request_id VARCHAR(36) NOT NULL, 
	payload_digest VARCHAR(64) NOT NULL, 
	buyer_user_id VARCHAR(36) NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	state VARCHAR(15) NOT NULL, 
	total_amount NUMERIC(18, 6) NOT NULL, 
	pay_deadline DATETIME(6), 
	CONSTRAINT pk_orders PRIMARY KEY (id), 
	CONSTRAINT uq_orders_session UNIQUE (id, session_id), 
	CONSTRAINT ck_orders_amount CHECK (total_amount >= 0), 
	CONSTRAINT uq_orders_request_id UNIQUE (request_id), 
	CONSTRAINT fk_orders_buyer_user_id_users FOREIGN KEY(buyer_user_id) REFERENCES users (id), 
	CONSTRAINT fk_orders_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id), 
	CONSTRAINT ck_orders_state CHECK (state IN ('pending_payment', 'confirmed', 'closed'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_orders_buyer_user_id ON orders (buyer_user_id);

CREATE TABLE refund_batches (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	cancelled_at DATETIME(6) NOT NULL, 
	cause VARCHAR(32) NOT NULL, 
	reason TEXT NOT NULL, 
	checked_ratio NUMERIC(5, 2) NOT NULL, 
	frozen_at DATETIME(6), 
	adjustment_reason TEXT, 
	CONSTRAINT pk_refund_batches PRIMARY KEY (id), 
	CONSTRAINT ck_batch_ratio CHECK (checked_ratio >= 0 AND checked_ratio <= 100), 
	CONSTRAINT uq_refund_batches_session_id UNIQUE (session_id), 
	CONSTRAINT fk_refund_batches_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE role_grants (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	account_kind VARCHAR(20) NOT NULL, 
	`role` VARCHAR(13) NOT NULL, 
	event_id VARCHAR(36), 
	session_id VARCHAR(36), 
	CONSTRAINT pk_role_grants PRIMARY KEY (id), 
	CONSTRAINT fk_role_grants_user_id_users FOREIGN KEY(user_id, account_kind) REFERENCES users (id, account_kind), 
	CONSTRAINT ck_grants_ordinary CHECK (account_kind = 'ordinary'), 
	CONSTRAINT ck_grants_scope CHECK ((role = 'organizer' AND event_id IS NOT NULL AND session_id IS NULL) OR (role = 'checker' AND session_id IS NOT NULL AND event_id IS NULL)), 
	CONSTRAINT uq_grants_event UNIQUE (user_id, event_id), 
	CONSTRAINT uq_grants_session UNIQUE (user_id, session_id), 
	CONSTRAINT ck_role_grants_role CHECK (`role` IN ('participant', 'organizer', 'checker', 'administrator')), 
	CONSTRAINT fk_role_grants_event_id_events FOREIGN KEY(event_id) REFERENCES events (id), 
	CONSTRAINT fk_role_grants_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE session_policies (
	session_id VARCHAR(36) NOT NULL, 
	venue_capacity INTEGER NOT NULL, 
	postponed_at DATETIME(6), 
	previous_starts_at DATETIME(6), 
	CONSTRAINT pk_session_policies PRIMARY KEY (session_id), 
	CONSTRAINT ck_policy_venue_capacity CHECK (venue_capacity >= 0), 
	CONSTRAINT fk_session_policies_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE session_zones (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	capacity INTEGER NOT NULL, 
	CONSTRAINT pk_session_zones PRIMARY KEY (id), 
	CONSTRAINT ck_zones_capacity CHECK (capacity >= 0), 
	CONSTRAINT uq_zones_session UNIQUE (id, session_id), 
	CONSTRAINT uq_zones_name UNIQUE (session_id, name), 
	CONSTRAINT fk_session_zones_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE payments (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	order_id VARCHAR(36) NOT NULL, 
	provider_transaction_id VARCHAR(128) NOT NULL, 
	original_account VARCHAR(191) NOT NULL, 
	amount NUMERIC(18, 6) NOT NULL, 
	state VARCHAR(12) NOT NULL, 
	paid_at DATETIME(6), 
	CONSTRAINT pk_payments PRIMARY KEY (id), 
	CONSTRAINT ck_payments_amount CHECK (amount >= 0), 
	CONSTRAINT fk_payments_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id), 
	CONSTRAINT uq_payments_provider_transaction_id UNIQUE (provider_transaction_id), 
	CONSTRAINT ck_payments_state CHECK (state IN ('pending', 'succeeded', 'failed', 'cancelled', 'late_success'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_payments_order_id ON payments (order_id);

CREATE TABLE session_seats (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	zone_id VARCHAR(36) NOT NULL, 
	label VARCHAR(128) NOT NULL, 
	CONSTRAINT pk_session_seats PRIMARY KEY (id), 
	CONSTRAINT fk_session_seats_zone_id_session_zones FOREIGN KEY(zone_id, session_id) REFERENCES session_zones (id, session_id), 
	CONSTRAINT uq_seats_session UNIQUE (id, session_id), 
	CONSTRAINT uq_seats_label UNIQUE (session_id, zone_id, label), 
	CONSTRAINT fk_session_seats_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE ticket_types (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	zone_id VARCHAR(36), 
	name VARCHAR(128) NOT NULL, 
	capacity INTEGER NOT NULL, 
	price NUMERIC(18, 6) NOT NULL, 
	enabled BOOL NOT NULL, 
	rules JSON NOT NULL, 
	CONSTRAINT pk_ticket_types PRIMARY KEY (id), 
	CONSTRAINT fk_ticket_types_zone_id_session_zones FOREIGN KEY(zone_id, session_id) REFERENCES session_zones (id, session_id), 
	CONSTRAINT uq_types_session UNIQUE (id, session_id), 
	CONSTRAINT ck_types_capacity CHECK (capacity >= 0), 
	CONSTRAINT ck_types_price CHECK (price >= 0), 
	CONSTRAINT fk_ticket_types_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE payment_results (
	payment_id VARCHAR(36) NOT NULL, 
	request_id VARCHAR(36) NOT NULL, 
	expected_state VARCHAR(12) NOT NULL, 
	recorded_at DATETIME(6) NOT NULL, 
	delivered_at DATETIME(6), 
	CONSTRAINT pk_payment_results PRIMARY KEY (payment_id), 
	CONSTRAINT ck_results_expected_state CHECK (expected_state IN ('succeeded','failed','cancelled')), 
	CONSTRAINT fk_payment_results_payment_id_payments FOREIGN KEY(payment_id) REFERENCES payments (id), 
	CONSTRAINT uq_payment_results_request_id UNIQUE (request_id), 
	CONSTRAINT ck_payment_results_expected_state CHECK (expected_state IN ('pending', 'succeeded', 'failed', 'cancelled', 'late_success'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE tickets (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	order_id VARCHAR(36) NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	ticket_type_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	holder_user_id VARCHAR(36) NOT NULL, 
	seat_id VARCHAR(36), 
	paid_price NUMERIC(18, 6) NOT NULL, 
	rule_snapshot JSON NOT NULL, 
	state VARCHAR(15) NOT NULL, 
	transfer_locked BOOL NOT NULL, 
	CONSTRAINT pk_tickets PRIMARY KEY (id), 
	CONSTRAINT fk_tickets_order_id_orders FOREIGN KEY(order_id, session_id) REFERENCES orders (id, session_id), 
	CONSTRAINT fk_tickets_ticket_type_id_ticket_types FOREIGN KEY(ticket_type_id, session_id) REFERENCES ticket_types (id, session_id), 
	CONSTRAINT fk_tickets_seat_id_session_seats FOREIGN KEY(seat_id, session_id) REFERENCES session_seats (id, session_id), 
	CONSTRAINT uq_tickets_identity UNIQUE (id, session_id, identity_key), 
	CONSTRAINT ck_tickets_price CHECK (paid_price >= 0), 
	CONSTRAINT fk_tickets_identity_key_identities FOREIGN KEY(identity_key) REFERENCES identities (identity_key), 
	CONSTRAINT fk_tickets_holder_user_id_users FOREIGN KEY(holder_user_id) REFERENCES users (id), 
	CONSTRAINT ck_tickets_state CHECK (state IN ('pending_payment', 'registered', 'refunding', 'refunded', 'cancelled', 'invalidated', 'checked_in', 'absent'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE absences (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	ticket_id VARCHAR(36) NOT NULL, 
	marked_at DATETIME(6) NOT NULL, 
	actor_id VARCHAR(36), 
	CONSTRAINT pk_absences PRIMARY KEY (id), 
	CONSTRAINT fk_absences_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_absences_actor_id_users FOREIGN KEY(actor_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE active_claims (
	ticket_id VARCHAR(36) NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	seat_id VARCHAR(36), 
	CONSTRAINT pk_active_claims PRIMARY KEY (ticket_id), 
	CONSTRAINT fk_active_claims_ticket_id_tickets FOREIGN KEY(ticket_id, session_id, identity_key) REFERENCES tickets (id, session_id, identity_key), 
	CONSTRAINT fk_active_claims_seat_id_session_seats FOREIGN KEY(seat_id, session_id) REFERENCES session_seats (id, session_id), 
	CONSTRAINT uq_claims_identity UNIQUE (session_id, identity_key), 
	CONSTRAINT uq_claims_seat UNIQUE (session_id, seat_id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE cancelled_tickets (
	ticket_id VARCHAR(36) NOT NULL, 
	batch_id VARCHAR(36) NOT NULL, 
	previous_state VARCHAR(32) NOT NULL, 
	CONSTRAINT pk_cancelled_tickets PRIMARY KEY (ticket_id), 
	CONSTRAINT fk_cancelled_tickets_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_cancelled_tickets_batch_id_refund_batches FOREIGN KEY(batch_id) REFERENCES refund_batches (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE checkins (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	ticket_id VARCHAR(36) NOT NULL, 
	checker_id VARCHAR(36) NOT NULL, 
	occurred_at DATETIME(6) NOT NULL, 
	credential_digest VARCHAR(64) NOT NULL, 
	origin VARCHAR(16) NOT NULL, 
	effective BOOL NOT NULL, 
	active_ticket VARCHAR(36) GENERATED ALWAYS AS (CASE WHEN effective = 1 THEN ticket_id ELSE NULL END) STORED, 
	CONSTRAINT pk_checkins PRIMARY KEY (id), 
	CONSTRAINT uq_checkins_effective UNIQUE (active_ticket), 
	CONSTRAINT fk_checkins_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_checkins_checker_id_users FOREIGN KEY(checker_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_checkins_ticket_id ON checkins (ticket_id);

CREATE TABLE corrections (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	ticket_id VARCHAR(36) NOT NULL, 
	applicant_id VARCHAR(36) NOT NULL, 
	from_state VARCHAR(32) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	reason TEXT NOT NULL, 
	review_reason TEXT, 
	reviewer_id VARCHAR(36), 
	CONSTRAINT pk_corrections PRIMARY KEY (id), 
	CONSTRAINT fk_corrections_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_corrections_applicant_id_users FOREIGN KEY(applicant_id) REFERENCES users (id), 
	CONSTRAINT fk_corrections_reviewer_id_users FOREIGN KEY(reviewer_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE credentials (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	ticket_id VARCHAR(36) NOT NULL, 
	token_digest VARCHAR(64) NOT NULL, 
	revoked_at DATETIME(6), 
	active_ticket_id VARCHAR(36) GENERATED ALWAYS AS (CASE WHEN revoked_at IS NULL THEN ticket_id ELSE NULL END) STORED, 
	CONSTRAINT pk_credentials PRIMARY KEY (id), 
	CONSTRAINT uq_credentials_current UNIQUE (active_ticket_id), 
	CONSTRAINT fk_credentials_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT uq_credentials_token_digest UNIQUE (token_digest)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE offline_events (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	device_event_id VARCHAR(36) NOT NULL, 
	bundle_id VARCHAR(36) NOT NULL, 
	ticket_id VARCHAR(36), 
	credential_digest VARCHAR(64) NOT NULL, 
	occurred_at DATETIME(6) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	reason TEXT NOT NULL, 
	review_reason TEXT, 
	reviewer_id VARCHAR(36), 
	CONSTRAINT pk_offline_events PRIMARY KEY (id), 
	CONSTRAINT uq_offline_events_device_event_id UNIQUE (device_event_id), 
	CONSTRAINT fk_offline_events_bundle_id_offline_bundles FOREIGN KEY(bundle_id) REFERENCES offline_bundles (id), 
	CONSTRAINT fk_offline_events_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_offline_events_reviewer_id_users FOREIGN KEY(reviewer_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE refunds (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	refund_key VARCHAR(128) NOT NULL, 
	payment_id VARCHAR(36) NOT NULL, 
	ticket_id VARCHAR(36), 
	amount NUMERIC(18, 6) NOT NULL, 
	state VARCHAR(9) NOT NULL, 
	reason TEXT NOT NULL, 
	completed_at DATETIME(6), 
	CONSTRAINT pk_refunds PRIMARY KEY (id), 
	CONSTRAINT ck_refunds_amount CHECK (amount >= 0), 
	CONSTRAINT uq_refunds_refund_key UNIQUE (refund_key), 
	CONSTRAINT fk_refunds_payment_id_payments FOREIGN KEY(payment_id) REFERENCES payments (id), 
	CONSTRAINT fk_refunds_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT ck_refunds_state CHECK (state IN ('pending', 'succeeded', 'failed'))
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE ticket_origins (
	ticket_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	holder_id VARCHAR(36) NOT NULL, 
	outward_used BOOL NOT NULL, 
	CONSTRAINT pk_ticket_origins PRIMARY KEY (ticket_id), 
	CONSTRAINT fk_ticket_origins_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_ticket_origins_identity_key_identities FOREIGN KEY(identity_key) REFERENCES identities (identity_key), 
	CONSTRAINT fk_ticket_origins_holder_id_users FOREIGN KEY(holder_id) REFERENCES users (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE transfers (
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	version INTEGER NOT NULL, 
	ticket_id VARCHAR(36) NOT NULL, 
	sender_id VARCHAR(36) NOT NULL, 
	recipient_id VARCHAR(36) NOT NULL, 
	recipient_identity VARCHAR(64) NOT NULL, 
	sender_identity VARCHAR(64) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	is_return BOOL NOT NULL, 
	expires_at DATETIME(6) NOT NULL, 
	active_ticket VARCHAR(36) GENERATED ALWAYS AS (CASE WHEN state = 'pending' THEN ticket_id ELSE NULL END) STORED, 
	CONSTRAINT pk_transfers PRIMARY KEY (id), 
	CONSTRAINT uq_transfer_pending UNIQUE (active_ticket), 
	CONSTRAINT fk_transfers_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id), 
	CONSTRAINT fk_transfers_sender_id_users FOREIGN KEY(sender_id) REFERENCES users (id), 
	CONSTRAINT fk_transfers_recipient_id_users FOREIGN KEY(recipient_id) REFERENCES users (id), 
	CONSTRAINT fk_transfers_recipient_identity_identities FOREIGN KEY(recipient_identity) REFERENCES identities (identity_key), 
	CONSTRAINT fk_transfers_sender_identity_identities FOREIGN KEY(sender_identity) REFERENCES identities (identity_key)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_transfers_ticket_id ON transfers (ticket_id);

CREATE TABLE wait_entries (
	sequence BIGINT NOT NULL AUTO_INCREMENT, 
	id VARCHAR(36) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	session_id VARCHAR(36) NOT NULL, 
	ticket_type_id VARCHAR(36) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	ticket_id VARCHAR(36), 
	active_key VARCHAR(160) GENERATED ALWAYS AS (CASE WHEN state = 'waiting' THEN CONCAT(identity_key, ':', session_id, ':', ticket_type_id) ELSE NULL END) STORED, 
	CONSTRAINT pk_wait_entries PRIMARY KEY (sequence), 
	CONSTRAINT uq_wait_active UNIQUE (active_key), 
	CONSTRAINT ck_wait_state CHECK (state IN ('waiting','promoted','withdrawn','expired','superseded')), 
	CONSTRAINT uq_wait_entries_id UNIQUE (id), 
	CONSTRAINT fk_wait_entries_user_id_users FOREIGN KEY(user_id) REFERENCES users (id), 
	CONSTRAINT fk_wait_entries_identity_key_identities FOREIGN KEY(identity_key) REFERENCES identities (identity_key), 
	CONSTRAINT fk_wait_entries_session_id_sessions FOREIGN KEY(session_id) REFERENCES sessions (id), 
	CONSTRAINT fk_wait_entries_ticket_type_id_ticket_types FOREIGN KEY(ticket_type_id) REFERENCES ticket_types (id), 
	CONSTRAINT fk_wait_entries_ticket_id_tickets FOREIGN KEY(ticket_id) REFERENCES tickets (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE INDEX ix_wait_entries_session_id ON wait_entries (session_id);

CREATE TABLE refund_cases (
	refund_id VARCHAR(36) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	batch_id VARCHAR(36), 
	ratio NUMERIC(5, 2) NOT NULL, 
	superseded BOOL NOT NULL, 
	CONSTRAINT pk_refund_cases PRIMARY KEY (refund_id), 
	CONSTRAINT fk_refund_cases_refund_id_refunds FOREIGN KEY(refund_id) REFERENCES refunds (id), 
	CONSTRAINT fk_refund_cases_batch_id_refund_batches FOREIGN KEY(batch_id) REFERENCES refund_batches (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE refund_results (
	refund_id VARCHAR(36) NOT NULL, 
	success BOOL NOT NULL, 
	recorded_at DATETIME(6) NOT NULL, 
	delivered_at DATETIME(6), 
	CONSTRAINT pk_refund_results PRIMARY KEY (refund_id), 
	CONSTRAINT fk_refund_results_refund_id_refunds FOREIGN KEY(refund_id) REFERENCES refunds (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_bin;
