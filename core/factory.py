from core.api import Services


# тут выбирается, какой бэкенд использовать
def create_services() -> Services:
    # пока работаем на заглушках
    from core.fake import create_fake_services
    return create_fake_services()
