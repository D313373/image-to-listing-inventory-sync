-- inventory_units JSON columns: discover + audit + heal + schema defaults. Idempotent, no column names assumed.
-- Back up first:  mysqldump s-mart inventory_units > /opt/backups/inventory_units-$(date -u +%Y%m%d-%H%M%S).sql
-- A "JSON column" here is any column of the current schema (DATABASE()) whose type is JSON or that carries CHECK (json_valid(col)).
-- '' fails that CHECK; NOT NULL columns heal to '{}', nullable ones to NULL.
-- Dry run by default: step 2/3 only PRINT the generated SQL. Re-run with  SET @apply = 1;  to execute it.
SET @apply = 0;
SET @tbl = 'inventory_units';
SET SESSION group_concat_max_len = 1000000;

-- 0. Discover the real JSON columns.
DROP TEMPORARY TABLE IF EXISTS tmp_json_cols;
CREATE TEMPORARY TABLE tmp_json_cols AS
SELECT c.COLUMN_NAME AS col, (c.IS_NULLABLE = 'YES') AS nullable, c.COLUMN_TYPE AS col_type
FROM information_schema.COLUMNS c
WHERE c.TABLE_SCHEMA = DATABASE() AND c.TABLE_NAME = @tbl
  AND (LOWER(c.COLUMN_TYPE) = 'json'
       OR EXISTS (SELECT 1 FROM information_schema.CHECK_CONSTRAINTS k
                  WHERE k.CONSTRAINT_SCHEMA = c.TABLE_SCHEMA AND k.TABLE_NAME = c.TABLE_NAME
                    AND LOWER(k.CHECK_CLAUSE) LIKE CONCAT('%json_valid(`', LOWER(c.COLUMN_NAME), '`)%')));
SELECT col, IF(nullable, 'NULL', 'NOT NULL') AS nullability, col_type FROM tmp_json_cols ORDER BY col;

-- 1. Audit: rows whose stored value is not valid JSON (expect none once the CHECKs exist).
SELECT GROUP_CONCAT(CONCAT('SELECT id, ''', col, ''' AS col FROM `', @tbl, '` WHERE `', col, '` IS NOT NULL AND NOT JSON_VALID(`', col, '`)')
                    SEPARATOR ' UNION ALL ') INTO @audit FROM tmp_json_cols;
SET @audit = COALESCE(@audit, 'SELECT NULL AS id, NULL AS col WHERE 1 = 0');
PREPARE s_audit FROM @audit; EXECUTE s_audit; DEALLOCATE PREPARE s_audit;

-- One unit (e.g. the one a PATCH 500s on): which JSON columns are invalid? Change @unit.
SET @unit = 63;
SELECT GROUP_CONCAT(CONCAT('SELECT ', @unit, ' AS id, ''', col, ''' AS col, JSON_VALID(`', col, '`) AS valid, `', col, '` IS NULL AS is_null FROM `', @tbl, '` WHERE id = ', @unit)
                    SEPARATOR ' UNION ALL ') INTO @one FROM tmp_json_cols;
SET @one = COALESCE(@one, 'SELECT NULL AS id, NULL AS col, NULL AS valid, NULL AS is_null WHERE 1 = 0');
PREPARE s_one FROM @one; EXECUTE s_one; DEALLOCATE PREPARE s_one;

-- 2. Heal (one UPDATE touching only invalid values).
SET @heal = NULL;
SELECT CONCAT('UPDATE `', @tbl, '` SET ',
       GROUP_CONCAT(CONCAT('`', col, '` = CASE WHEN `', col, '` IS NOT NULL AND NOT JSON_VALID(`', col, '`) THEN ', IF(nullable, 'NULL', '''{}'''), ' ELSE `', col, '` END') SEPARATOR ', '))
  INTO @heal FROM tmp_json_cols HAVING COUNT(*) > 0;
SELECT @heal AS heal_sql;
SET @sql = IF(@apply = 1 AND @heal IS NOT NULL, @heal, 'SELECT ''heal skipped (dry run or no JSON columns)'' AS note');
PREPARE s_heal FROM @sql; EXECUTE s_heal; DEALLOCATE PREPARE s_heal;

-- 3. Schema defaults, so an INSERT that omits a column can never bind '' (NOT NULL -> '{}', nullable -> NULL).
--    MariaDB >= 10.2.1 allows literal TEXT defaults; check first:  SHOW CREATE TABLE inventory_units\G
SET @defaults = NULL;
SELECT CONCAT('ALTER TABLE `', @tbl, '` ',
       GROUP_CONCAT(CONCAT('ALTER COLUMN `', col, '` SET DEFAULT ', IF(nullable, 'NULL', '''{}''')) SEPARATOR ', '))
  INTO @defaults FROM tmp_json_cols HAVING COUNT(*) > 0;
SELECT @defaults AS defaults_sql;
SET @sql = IF(@apply = 1 AND @defaults IS NOT NULL, @defaults, 'SELECT ''defaults skipped (dry run or no JSON columns)'' AS note');
PREPARE s_def FROM @sql; EXECUTE s_def; DEALLOCATE PREPARE s_def;

DROP TEMPORARY TABLE IF EXISTS tmp_json_cols;
