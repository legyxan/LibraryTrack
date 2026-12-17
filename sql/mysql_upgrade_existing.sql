-- Обновление БД library_db, УЖЕ созданной по прежнему дампу (без phone/passport/..., с CASCADE и DATETIME в sessions),
-- до схемы, которую ожидает приложение. Выполнить один раз:  mysql -u root -p library_db < sql/mysql_upgrade_existing.sql
-- Если данные в старой БД не нужны — проще: DROP DATABASE library_db; и запустить приложение (оно создаст всё само).
-- Перед запуском сделайте резервную копию (mysqldump).

USE library_db;

-- 1. Недостающие поля формуляра
ALTER TABLE readers
  ADD COLUMN phone           VARCHAR(50)  DEFAULT NULL,
  ADD COLUMN passport        VARCHAR(100) DEFAULT NULL,
  ADD COLUMN passport_issued VARCHAR(255) DEFAULT NULL,
  ADD COLUMN reader_since    VARCHAR(50)  DEFAULT NULL;

-- 2. Сессии: срок хранится числом (Unix-секунды); старые сессии сбрасываем
DELETE FROM sessions;
ALTER TABLE sessions MODIFY expires DOUBLE NOT NULL;

-- 3. История не должна удаляться каскадом: убираем ON DELETE CASCADE у copies и loans
ALTER TABLE copies DROP FOREIGN KEY fk_copies_books;
ALTER TABLE copies ADD CONSTRAINT fk_copies_books FOREIGN KEY (book_id) REFERENCES books (id);
ALTER TABLE loans DROP FOREIGN KEY fk_loans_copies;
ALTER TABLE loans DROP FOREIGN KEY fk_loans_readers;
ALTER TABLE loans ADD CONSTRAINT fk_loans_copies  FOREIGN KEY (copy_id)   REFERENCES copies (id);
ALTER TABLE loans ADD CONSTRAINT fk_loans_readers FOREIGN KEY (reader_id) REFERENCES readers (id);

-- 4. Запрет второй активной выдачи экземпляра
ALTER TABLE loans
  ADD COLUMN active_copy INT GENERATED ALWAYS AS (IF(returned IS NULL, copy_id, NULL)) STORED,
  ADD UNIQUE KEY one_active_loan (active_copy);

-- 5. Обязательные поля
ALTER TABLE readers MODIFY student VARCHAR(50) NOT NULL, MODIFY grp VARCHAR(50) NOT NULL, MODIFY reg_date DATE NOT NULL, MODIFY status VARCHAR(20) NOT NULL;
ALTER TABLE books   MODIFY authors TEXT NOT NULL, MODIFY category VARCHAR(100) NOT NULL;
ALTER TABLE copies  MODIFY status VARCHAR(20) NOT NULL, MODIFY reg_date DATE NOT NULL;
ALTER TABLE loans   MODIFY user_name VARCHAR(255) NOT NULL;
ALTER TABLE journal MODIFY user_name VARCHAR(255) NOT NULL, MODIFY action VARCHAR(100) NOT NULL, MODIFY at DATETIME NOT NULL, MODIFY type VARCHAR(50) NOT NULL;
-- Триггеры защиты журнала приложение создаёт само при запуске.
