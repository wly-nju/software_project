-- Execute as a local database administrator after replacing the placeholder below.
-- This creates only the dedicated course database/account; it does not drop any data.
CREATE DATABASE IF NOT EXISTS ticketing_lab3
    CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'ticketing_lab3'@'127.0.0.1'
    IDENTIFIED BY 'CHANGE_ME_LOCALLY';

GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES
    ON ticketing_lab3.* TO 'ticketing_lab3'@'127.0.0.1';
