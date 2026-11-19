-- Roles and database for the korpg test server. Run once by the Postgres
-- image at first start (see start.sh).

CREATE ROLE k_trust LOGIN;

CREATE ROLE k_clear LOGIN PASSWORD 'clear-pw';

-- md5 password storage, so the md5 auth method can be tested.
SET password_encryption = 'md5';
CREATE ROLE k_md5 LOGIN PASSWORD 'md5-pw';
RESET password_encryption;

CREATE ROLE k_scram LOGIN PASSWORD 'scram-pw';

CREATE ROLE k_tls LOGIN PASSWORD 'tls-pw';

CREATE DATABASE korpg OWNER k_scram;

GRANT CONNECT ON DATABASE korpg TO k_trust, k_clear, k_md5, k_scram, k_tls;
