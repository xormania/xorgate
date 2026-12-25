<?php

declare(strict_types=1);

namespace DoctrineMigrations;

use Doctrine\DBAL\Schema\Schema;
use Doctrine\Migrations\AbstractMigration;

final class Version20261224000000 extends AbstractMigration
{
    public function getDescription(): string
    {
        return 'Bind project versions to durable orchestration sessions and checkpoint both worker feeds.';
    }

    public function up(Schema $schema): void
    {
        $this->addSql('ALTER TABLE registry_request DROP CONSTRAINT registry_request_action');
        $this->addSql("ALTER TABLE registry_request ADD CONSTRAINT registry_request_action CHECK (action IN ('register','update','record_execution','prepare_xorchestrate'))");
        $this->addSql(<<<'SQL'
            CREATE TABLE xorchestrate_session (
                id UUID PRIMARY KEY,
                project_id UUID NOT NULL REFERENCES managed_project(id) ON DELETE CASCADE,
                project_version INT NOT NULL,
                revision VARCHAR(64) NOT NULL,
                setup_sha256 CHAR(64) NOT NULL,
                desired JSONB NOT NULL,
                prepared_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                observed JSONB,
                observed_at TIMESTAMPTZ,
                organization JSONB,
                termination JSONB,
                interruption JSONB,
                events_after BIGINT NOT NULL DEFAULT 0,
                telemetry_after BIGINT NOT NULL DEFAULT 0,
                removed_at TIMESTAMPTZ,
                forced BOOLEAN NOT NULL DEFAULT FALSE
            )
            SQL);
        $this->addSql('CREATE UNIQUE INDEX xorchestrate_current ON xorchestrate_session(project_id) WHERE removed_at IS NULL');
        $this->addSql('CREATE INDEX xorchestrate_recent ON xorchestrate_session(project_id, prepared_at DESC)');
        $this->addSql(<<<'SQL'
            CREATE TABLE xorchestrate_observation (
                orchestration_id UUID NOT NULL REFERENCES xorchestrate_session(id) ON DELETE CASCADE,
                stream VARCHAR(16) NOT NULL CHECK (stream IN ('events', 'telemetry')),
                seq BIGINT NOT NULL CHECK (seq > 0),
                payload JSONB NOT NULL,
                PRIMARY KEY (orchestration_id, stream, seq)
            )
            SQL);
    }

    public function down(Schema $schema): void
    {
        $this->addSql('DROP TABLE xorchestrate_observation, xorchestrate_session');
        $this->addSql("DELETE FROM registry_request WHERE action = 'prepare_xorchestrate'");
        $this->addSql('ALTER TABLE registry_request DROP CONSTRAINT registry_request_action');
        $this->addSql("ALTER TABLE registry_request ADD CONSTRAINT registry_request_action CHECK (action IN ('register','update','record_execution'))");
    }
}
