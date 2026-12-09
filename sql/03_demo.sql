INSERT INTO risk.instrument (ticker, name) VALUES
    ('ALFA', 'Альфа'), ('BETA', 'Бета'), ('GAMMA', 'Гамма')
ON CONFLICT (ticker) DO NOTHING;
