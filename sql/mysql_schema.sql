-- LibraryTrack — схема MySQL 8 / MariaDB 10.5+ (InnoDB, utf8mb4).
-- Приложение выполняет этот файл само при каждом запуске (команды безопасны для повторного запуска:
-- таблицы создаются только если их нет, триггеры пересоздаются). Вручную:  mysql -u root -p < sql/mysql_schema.sql
-- Правила хранения: «пусто» = NULL; книга не возвращена, пока loans.returned IS NULL.

CREATE DATABASE IF NOT EXISTS library_db CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE library_db;

-- Пользователи (пароль — PBKDF2-SHA256, соль и хеш)
CREATE TABLE IF NOT EXISTS users (
  id    INT AUTO_INCREMENT PRIMARY KEY,
  login VARCHAR(50)  NOT NULL UNIQUE,
  name  VARCHAR(255) NOT NULL,
  salt  VARCHAR(255) NOT NULL,
  hash  VARCHAR(255) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Сессии входа (expires — время окончания, Unix-секунды)
CREATE TABLE IF NOT EXISTS sessions (
  token   VARCHAR(255) PRIMARY KEY,
  user_id INT NOT NULL,
  expires DOUBLE NOT NULL,
  CONSTRAINT fk_sessions_users FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Книги (authors — JSON-массив в тексте)
CREATE TABLE IF NOT EXISTS books (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  title       VARCHAR(500) NOT NULL,
  authors     TEXT NOT NULL,
  publisher   VARCHAR(255) DEFAULT NULL,
  year        INT DEFAULT NULL,
  isbn        VARCHAR(50)  DEFAULT NULL,
  category    VARCHAR(100) NOT NULL,
  description TEXT DEFAULT NULL,
  archived    TINYINT(1) NOT NULL DEFAULT 0,
  lit         VARCHAR(20) NOT NULL DEFAULT 'Учебная'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Читатели (поля бумажного формуляра)
CREATE TABLE IF NOT EXISTS readers (
  id              INT AUTO_INCREMENT PRIMARY KEY,
  ticket          VARCHAR(50)  NOT NULL UNIQUE,
  fio             VARCHAR(255) NOT NULL,
  student         VARCHAR(50)  DEFAULT NULL UNIQUE,
  grp             VARCHAR(50)  DEFAULT NULL,
  reg_date        DATE NOT NULL,
  status          VARCHAR(20)  NOT NULL,
  birth_year      INT DEFAULT NULL,
  nationality     VARCHAR(100) DEFAULT NULL,
  education       VARCHAR(255) DEFAULT NULL,
  profession      VARCHAR(255) DEFAULT NULL,
  school          VARCHAR(255) DEFAULT NULL,
  address         VARCHAR(500) DEFAULT NULL,
  phone           VARCHAR(50)  DEFAULT NULL,
  passport        VARCHAR(100) DEFAULT NULL,
  passport_issued VARCHAR(255) DEFAULT NULL,
  reader_since    VARCHAR(50)  DEFAULT NULL,
  kind            VARCHAR(20)  NOT NULL DEFAULT 'Студент',
  reg_years       VARCHAR(50)  DEFAULT NULL,
  CONSTRAINT chk_readers_status CHECK (status IN ('Активен', 'Неактивен'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Экземпляры книг
CREATE TABLE IF NOT EXISTS copies (
  id       INT AUTO_INCREMENT PRIMARY KEY,
  inv      VARCHAR(50) NOT NULL UNIQUE,
  book_id  INT NOT NULL,
  status   VARCHAR(20) NOT NULL,
  price    DECIMAL(10,2) DEFAULT NULL,
  reg_date DATE NOT NULL,
  checked  DATE DEFAULT NULL,
  wo_date   DATE DEFAULT NULL,
  wo_reason VARCHAR(255) DEFAULT NULL,
  CONSTRAINT fk_copies_books FOREIGN KEY (book_id) REFERENCES books (id),
  CONSTRAINT chk_copies_status CHECK (status IN ('В библиотеке', 'Выдан', 'Утерян', 'Списан'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Выдачи. active_copy = copy_id, пока книга не возвращена; UNIQUE по нему запрещает вторую активную выдачу экземпляра.
CREATE TABLE IF NOT EXISTS loans (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  copy_id     INT NOT NULL,
  reader_id   INT NOT NULL,
  issued      DATE NOT NULL,
  due         DATE NOT NULL,
  returned    DATE DEFAULT NULL,
  user_name   VARCHAR(255) NOT NULL,
  active_copy INT GENERATED ALWAYS AS (IF(returned IS NULL, copy_id, NULL)) STORED,
  UNIQUE KEY one_active_loan (active_copy),
  CONSTRAINT fk_loans_copies  FOREIGN KEY (copy_id)   REFERENCES copies (id),
  CONSTRAINT fk_loans_readers FOREIGN KEY (reader_id) REFERENCES readers (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Журнал действий (только добавление — см. триггеры ниже)
CREATE TABLE IF NOT EXISTS journal (
  id        INT AUTO_INCREMENT PRIMARY KEY,
  user_name VARCHAR(255) NOT NULL,
  action    VARCHAR(100) NOT NULL,
  at        DATETIME NOT NULL,
  type      VARCHAR(50)  NOT NULL,
  ref_id    INT DEFAULT NULL,
  note      TEXT DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Снимок прежних значений для отмены пакетного списания / возврата в фонд.
-- Отдельная строка на экземпляр: объём операции не ограничен размером поля note в журнале.
CREATE TABLE IF NOT EXISTS writeoff_items (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  batch_id    INT NOT NULL,
  copy_id     INT NOT NULL,
  old_status  VARCHAR(30) NOT NULL,
  old_date    DATE DEFAULT NULL,
  old_reason  VARCHAR(255) DEFAULT NULL,
  new_status  VARCHAR(30) NOT NULL,
  new_date    DATE DEFAULT NULL,
  new_reason  VARCHAR(255) DEFAULT NULL,
  KEY idx_writeoff_items_batch (batch_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Защита журнала и истории выдач на уровне БД
DROP TRIGGER IF EXISTS journal_no_update;
CREATE TRIGGER journal_no_update BEFORE UPDATE ON journal FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'journal is append-only';
DROP TRIGGER IF EXISTS journal_no_delete;
CREATE TRIGGER journal_no_delete BEFORE DELETE ON journal FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'journal is append-only';
DROP TRIGGER IF EXISTS loans_no_delete;
CREATE TRIGGER loans_no_delete BEFORE DELETE ON loans FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'loan history cannot be deleted';
