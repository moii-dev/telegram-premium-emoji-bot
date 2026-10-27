from aiogram.fsm.state import State, StatesGroup


class Flow(StatesGroup):
    mosaic_photo = State()
    mosaic_grid = State()
    new_title = State()
    add = State()
    delete = State()
    photo = State()
    title = State()
    confirm_pack = State()
    rename = State()
    clip = State()
