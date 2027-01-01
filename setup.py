import setuptools

VERSION = '1.0.0'
REPOSITORY = 'https://github.com/nbtk/momonga'

with open('README.md', 'r', encoding='utf-8') as f:
    # the page on PyPI stays as it is, so its links go to the documents of this version
    long_description = f.read().replace(f'{REPOSITORY}/blob/main/', f'{REPOSITORY}/blob/v{VERSION}/')


setuptools.setup(
    name='momonga',
    version=VERSION,
    description='Python Route B Library: A Communicator for Low-voltage Smart Electric Energy Meters',
    long_description=long_description,
    long_description_content_type='text/markdown',
    url=REPOSITORY,
    project_urls={
        'Release Notes': f'{REPOSITORY}/releases',
        'Issues': f'{REPOSITORY}/issues',
    },
    author='nbtk',
    license_expression='MIT',
    classifiers=[
        'Development Status :: 5 - Production/Stable',
        'Programming Language :: Python :: 3',
        'Programming Language :: Python :: 3.11',
        'Programming Language :: Python :: 3.12',
        'Programming Language :: Python :: 3.13',
        'Programming Language :: Python :: 3.14',
        'Typing :: Typed',
    ],
    packages=setuptools.find_packages(exclude=['tests', 'tests.*']),
    package_data={'momonga': ['py.typed']},
    install_requires=[
        'pyserial~=3.5',
    ],
    python_requires='>=3.11',
)
