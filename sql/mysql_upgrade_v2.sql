-- Обновление существующей БД library_db до версии 2 (тип читателя, 4 года формуляра, вид литературы, списание).
-- ВАЖНО: приложение выполняет то же самое автоматически при запуске (функция migrate в server.py),
-- этот файл нужен только если хотите обновить базу вручную. Выполнять ОДИН раз, после резервной копии:
--   mysql -u root -p library_db < sql/mysql_upgrade_v2.sql

USE library_db;

ALTER TABLE books   ADD COLUMN lit VARCHAR(20) NOT NULL DEFAULT 'Учебная';
ALTER TABLE readers ADD COLUMN kind VARCHAR(20) NOT NULL DEFAULT 'Студент';
ALTER TABLE readers ADD COLUMN reg_years VARCHAR(50) DEFAULT NULL;
ALTER TABLE readers MODIFY student VARCHAR(50) DEFAULT NULL;   -- у преподавателя студенческого билета нет
ALTER TABLE readers MODIFY grp VARCHAR(50) DEFAULT NULL;
ALTER TABLE copies  ADD COLUMN wo_date DATE DEFAULT NULL;
ALTER TABLE copies  ADD COLUMN wo_reason VARCHAR(255) DEFAULT NULL;
UPDATE readers SET reg_years = YEAR(reg_date) WHERE reg_years IS NULL;
UPDATE books SET lit = 'Художественная' WHERE LOWER(category) IN ('литература','художественная литература','художественная','проза','поэзия','фантастика','детектив','классика');
